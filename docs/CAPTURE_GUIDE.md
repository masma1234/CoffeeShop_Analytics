# Recording footage for the café pilot

One page for the café owner. Nothing here is legal advice: check the rules that
apply to your café before recording.

## 1. Permission and notice

- Get the café owner's written permission. Say who may see the footage, where it
  is stored, and on what date it will be deleted. **The owner chooses that date.**
- Tell staff, and put a visible notice at the entrance before recording starts.
- Do not record toilets, changing areas or payment card keypads. No audio is needed.
- No face recognition is used and nobody is identified.

## 2. Camera position

- Mount it high, looking down at the counter and pickup area. Fix it so it cannot
  move. If it is bumped, stop and start a new recording.
- Keep the same position for every session.
- Cups must be large enough for the detector, which shrinks its input to 512
  pixels wide: `cup pixels = 512 × 8 cm ÷ width of the area looked at, in cm`.
  Aim for **at least 16** (an area up to about 2.5 m wide). A 6 m view gives only
  about 7, which is too small; a wider view needs a counter crop set up in the
  software. This target is a design estimate, not yet measured on café footage.
- To count people coming in, the door must be fully visible with about one metre
  on each side.

## 3. Picture and frame rate

- 1920×1080 if the recorder offers it. Aim for at least **10 frames per second**.
  The software is only tested down to 5.
- Keep normal lighting. Avoid a window directly behind the counter.
- Turn off "motion-only" recording if possible.

## 4. Clocks

- Set the recorder and the till to the same network time. Before each session,
  film the till's clock screen for a few seconds, and note any difference.
- Note the time zone.

## 5. What to record

Aim for 10 or more separate sessions of 10 to 20 minutes each, on different days:
quiet and busy times, morning, afternoon and evening light, crowding at the
counter, and staff restocking. Keep sessions whole; do not cut out "boring" parts.
This is a starting proposal, not a proven sufficient amount.

For the same periods, export the till's sales lines (CSV is fine) with time,
item code, quantity, payment status and till number. Leave card and customer
details out.

## 6. Exporting clips

- Export the original files from the recorder. Do not film a screen, and do not
  re-compress, speed up or add overlays.
- MP4 (H.264) is preferred. Trimming without re-encoding is fine.
- Name each file `camera_date_starttime`, for example `counter_2027-01-15_0900.mp4`,
  where the time is when the first frame was captured.
- Hand the files over on an encrypted drive. Do not send them by chat or e-mail.
