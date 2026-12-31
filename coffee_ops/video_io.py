"""Local PTS decoding and MP4 encoding in bounded, deadline-controlled workers."""
from __future__ import annotations

from fractions import Fraction
import multiprocessing as mp
from pathlib import Path
import queue


ENCODER_TIME_BASE=Fraction(1,60000)


def source_position(frame,previous=None):
    if type(frame.pts) is not int or frame.time_base is None or frame.time_base<=0:
        raise ValueError("Missing or invalid presentation timestamp; no FPS-based fabrication")
    position=Fraction(frame.pts)*frame.time_base
    if previous is not None and position<=previous:raise ValueError("Video PTS must strictly increase")
    return position


def _put(output,item,stop):
    while not stop.is_set():
        try:output.put(item,timeout=.1);return
        except queue.Full:continue


def decode_frames(container,stream,skip_corrupt=False):
    """Yield (index, frame, seconds since first frame, gap) from real PTS; fail on a cut-off file.

    Truncation is judged by demuxed packets: an edit list (stream-copied trim)
    legitimately yields fewer frames than the file stores.

    With skip_corrupt, a packet or frame the decoder reports as damaged starts a gap that
    lasts to the next keyframe; `gap` is the reason on the first frame after it. A gap with
    no frame after it ends the stream as (None, None, seconds, reason). Damage that runs to
    the last packet is still a cut-off file. Damage the decoder does not report is invisible.

    AVI stores a time slot per picture and no presentation time: frame.pts is a guess, wrong
    before a dropped frame and out of order with B-frames. The slot of the packet that released
    a picture (frame.dts) is used instead, and written back to frame.pts. With reordered H.264
    the last pictures have no such packet and follow at one frame interval, so a drop among
    them leaves no trace, and damage is never skipped. Other codecs that reorder are left as is.
    """
    import av
    previous,first,index,packets,interval,end=None,None,0,0,Fraction(0),Fraction(0)
    gap,skipping,bad_tail=None,False,False
    avi=container.format.name=="avi"
    by_slot=avi and (stream.codec_context.name=="h264" or not stream.codec_context.has_b_frames)
    reordered=by_slot and bool(stream.codec_context.has_b_frames)
    if reordered:skip_corrupt=False  # after a skipped stretch the pictures cannot be re-timed
    slot,step,stamp,decoded=None,None,None,0
    for packet in container.demux(stream):
        frames,broken=[],False
        if packet.size:
            packets+=1
            if by_slot and packet.dts is not None:
                if slot is not None and packet.dts>slot:step=min(step or packet.dts-slot,packet.dts-slot)
                slot=packet.dts
            if packet.is_corrupt:
                if not skip_corrupt:raise OSError("Truncated or corrupt video packet")
                broken=True
            else:
                bad_tail=False
                # A variable-rate recording may hold its last frame for seconds; the packet says how long.
                starts=packet.dts if by_slot else packet.pts
                if starts is not None and packet.duration:end=max(end,(starts+packet.duration)*packet.time_base)
                if skipping and packet.is_keyframe:
                    stream.codec_context.flush_buffers()  # drop whatever the skipped packets left behind
                    skipping=False
        if not broken:
            # Skipped packets are still decoded: a tail that stays damaged must not pass as a gap.
            try:frames=packet.decode()
            except av.error.InvalidDataError:
                if not skip_corrupt:raise
                broken=True
            else:
                if skipping:frames=[]
        if broken and not skipping:
            # Frames already inside the decoder came from intact packets: keep them, then start clean.
            # Anything shown at or after the damaged picture belongs to the gap.
            try:frames=[f for f in stream.codec_context.decode(None)
                        if packet.pts is None or f.pts is None or f.pts<packet.pts]
            except av.error.InvalidDataError:pass
            stream.codec_context.flush_buffers()
        for frame in [*frames,None] if broken else frames:
            if frame is None or skip_corrupt and frame.is_corrupt:
                gap,skipping,bad_tail="damaged video skipped up to the next keyframe",True,True
                break  # nothing decoded after a damaged picture is kept
            if by_slot:
                if reordered and frame.is_corrupt:raise OSError("Truncated or corrupt video frame")
                # Only the flush at the end of the file releases pictures without a packet.
                if frame.dts is not None:stamp=frame.dts
                elif stamp is not None and not packet.size:stamp+=step or 1
                else:raise ValueError("Missing or invalid presentation timestamp; no FPS-based fabrication")
                frame.pts,decoded=stamp,decoded+1
            position=source_position(frame,previous)
            if first is None:
                # Damage before the first good frame must not move the clock's origin.
                first=stream.start_time*stream.time_base if gap and stream.start_time is not None else position
            elif not gap:interval=position-previous
            previous=position
            yield index,frame,position-first,gap
            index,gap=index+1,None
    if bad_tail:raise OSError("Truncated or corrupt video: the damage runs to the end of the file")
    if reordered and (decoded!=packets or stream.frames<=0):
        raise OSError("Truncated or corrupt video: pictures cannot all be timed")
    if stream.frames>0:
        # AVI declares time slots, and a dropped frame is an empty slot rather than missing data.
        if by_slot:
            if slot is None or slot+(step or 1)<stream.frames:raise OSError("Truncated video: ends before its declared length")
        elif packets<stream.frames:raise OSError("Truncated video: fewer packets than declared")
    else:
        # Matroska and similar store a duration but no frame count.
        declared=_declared_end(container,stream)
        reached=None if previous is None else max(previous+interval,end)
        if declared is not None and reached is not None and reached<declared-max(Fraction(1,2),5*interval):
            raise OSError("Truncated video: ends before its declared duration")
    if gap and first is not None and previous is not None:yield None,None,max(previous+interval,end)-first,gap


def _declared_end(container,stream):
    """Where the video should end, in seconds, or None when the file does not say."""
    tag=stream.metadata.get("DURATION")  # Matroska per-stream "HH:MM:SS.fraction"
    if tag:
        try:
            hours,minutes,seconds=tag.split(":")
            return 3600*int(hours)+60*int(minutes)+Fraction(seconds)
        except ValueError:
            pass  # unreadable tag: fall back to the other durations
    if stream.duration is not None:return (stream.duration+(stream.start_time or 0))*stream.time_base
    # A container duration covers its longest stream, so trust it only for video alone.
    if container.duration and len(container.streams)==1:return Fraction(container.duration,1000000)
    return None


def _decode_pts(source,output,stop,skip_corrupt=False):
    try:
        import av
        with av.open(source,timeout=15) as container:
            if not container.streams.video:raise ValueError("Input contains no video stream")
            stream=container.streams.video[0]
            _put(output,("metadata",{"width":stream.width,"height":stream.height,
                "rate":str(stream.average_rate or Fraction(25)),"time_base":str(stream.time_base),
                "declared_frames":stream.frames,"declared_duration_seconds":float(stream.duration*stream.time_base) if stream.duration is not None else None}),stop)
            count=0
            for index,frame,offset,gap in decode_frames(container,stream,skip_corrupt):
                if stop.is_set():return
                if gap:_put(output,("gap",(offset,gap)),stop)
                if frame is None:continue
                count+=1
                _put(output,("frame",(index,frame.pts,str(frame.time_base),offset,frame.to_ndarray(format="bgr24"))),stop)
            _put(output,("eof",count),stop)
    except Exception as exc:_put(output,("error",f"{type(exc).__name__}: {exc}"),stop)


def _encode_pts(destination,width,height,rate,inputs,status,stop):
    try:
        import av
        import numpy as np
        with av.open(destination,mode="w",format="mp4") as container:
            stream=container.add_stream("mpeg4",rate=Fraction(rate))
            stream.width=width+width%2;stream.height=height+height%2
            stream.pix_fmt="yuv420p";stream.bit_rate=2_000_000
            stream.time_base=ENCODER_TIME_BASE;stream.codec_context.time_base=ENCODER_TIME_BASE
            stream.codec_context.max_b_frames=0
            while not stop.is_set():
                try:item=inputs.get(timeout=.1)
                except queue.Empty:continue
                if item is None:break
                image,pts=item
                if image.shape[:2]!=(height,width):raise ValueError("Frame dimensions changed during encoding")
                if width%2 or height%2:image=np.pad(image,((0,height%2),(0,width%2),(0,0)))
                frame=av.VideoFrame.from_ndarray(image,format="bgr24")
                frame.pts=pts;frame.time_base=ENCODER_TIME_BASE
                for packet in stream.encode(frame):container.mux(packet)
            for packet in stream.encode():container.mux(packet)
        status.put(("ok",None))
    except Exception as exc:status.put(("error",f"{type(exc).__name__}: {exc}"))


def _close_process(process,queues,stop):
    stop.set();process.join(timeout=1)
    if process.is_alive():process.terminate();process.join(timeout=2)
    for q in queues:q.close();q.cancel_join_thread()


class PTSVideoInput:
    def __init__(self,source,timeout=15,skip_corrupt=False):
        if not Path(source).is_file():raise FileNotFoundError(source)
        ctx=mp.get_context("spawn");self.queue=ctx.Queue(maxsize=2);self.stop=ctx.Event()
        self.timeout=timeout;self.metadata={};self.closed=False
        self.gaps=[]  # (seconds, reason) received and not yet taken by the consumer
        self.process=ctx.Process(target=_decode_pts,args=(str(source),self.queue,self.stop,skip_corrupt),daemon=True)
        self.process.start()

    def __iter__(self):
        while True:
            try:kind,data=self.queue.get(timeout=self.timeout)
            except queue.Empty as exc:raise TimeoutError("PTS decoder read deadline exceeded") from exc
            if kind=="error":raise OSError(data)
            if kind=="metadata":self.metadata=data
            elif kind=="gap":self.gaps.append(data)
            elif kind=="frame":yield data
            elif kind=="eof":
                if not data:raise ValueError("Input contains no decoded frames")
                return

    def close(self):
        if not self.closed:
            _close_process(self.process,[self.queue],self.stop);self.closed=True


class PTSVideoWriter:
    def __init__(self,destination,width,height,rate,timeout=30):
        if Path(destination).exists():raise FileExistsError(destination)
        ctx=mp.get_context("spawn");self.queue=ctx.Queue(maxsize=2);self.status=ctx.Queue(maxsize=1);self.stop=ctx.Event()
        self.timeout=timeout;self.closed=False;self.previous=-1;self.max_rounding_error=0.
        self.process=ctx.Process(target=_encode_pts,args=(str(destination),width,height,rate,self.queue,self.status,self.stop),daemon=True)
        self.process.start()

    def write(self,image,seconds):
        pts=round(Fraction(seconds)/ENCODER_TIME_BASE)
        if pts<=self.previous:raise ValueError("Output timestamp precision cannot represent this frame ordering")
        self.previous=pts
        self.max_rounding_error=max(self.max_rounding_error,float(abs(Fraction(seconds)-pts*ENCODER_TIME_BASE)))
        self._put((image,pts))

    def _put(self,item):
        if not self.process.is_alive():
            self._result(.2)
            raise RuntimeError("Encoder exited before completing the video")
        try:self.queue.put(item,timeout=self.timeout)
        except queue.Full as exc:raise TimeoutError("MP4 encoder input deadline exceeded") from exc

    def _result(self,timeout):
        try:kind,data=self.status.get(timeout=timeout)
        except queue.Empty as exc:raise TimeoutError("MP4 encoder completion deadline exceeded") from exc
        if kind=="error":raise RuntimeError(data)

    def close(self,abort=False):
        if self.closed:return
        try:
            if not abort:
                self._put(None);self._result(self.timeout)
        finally:
            _close_process(self.process,[self.queue,self.status],self.stop);self.closed=True
