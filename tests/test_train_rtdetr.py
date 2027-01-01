"""Fine-tuning script on a tiny untrained model and generated shapes; no accuracy claim."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np

HAS = importlib.util.find_spec("transformers") is not None


def make_dataset(root: Path) -> Path:
    images = []
    for index, split in enumerate(["train", "train", "train", "train", "val", "test"]):
        pixels = np.full((64, 96, 3), 40 + index * 20, dtype=np.uint8)
        cv2.rectangle(pixels, (10 + index, 12), (40 + index, 50), (0, 0, 255), -1)
        cv2.imwrite(str(root / f"{index}.png"), pixels)
        (root / f"{index}.txt").write_text(f"0 {(25 + index) / 96} {31 / 64} {30 / 96} {38 / 64}\n")
        images.append({"image": f"{index}.png", "label": f"{index}.txt", "split": split, "width": 96, "height": 64,
                       "camera_id": split, "environment_id": split, "video_id": split})
    path = root / "manifest.json"
    path.write_text(json.dumps({"dataset_version": "generated-shapes", "synthetic": True,
                                "classes": {"0": "coffee_cup"}, "images": images}))
    return path


def make_checkpoint(root: Path) -> Path:
    import torch
    from transformers import RTDetrResNetConfig, RTDetrV2Config, RTDetrV2ForObjectDetection
    from coffee_ops.detector import rtdetr_image_processor_class
    torch.manual_seed(0)
    backbone = RTDetrResNetConfig(embedding_size=16, hidden_sizes=[16, 32, 64, 128], depths=[1, 1, 1, 1],
                                  layer_type="basic", out_indices=[2, 3, 4])
    RTDetrV2ForObjectDetection(RTDetrV2Config(
        backbone_config=backbone, use_pretrained_backbone=False, num_labels=3, num_queries=10, num_denoising=4,
        encoder_hidden_dim=32, encoder_in_channels=[32, 64, 128], encoder_attention_heads=4, encoder_ffn_dim=64,
        encoder_layers=1, decoder_in_channels=[32, 32, 32], d_model=32, decoder_attention_heads=4,
        decoder_ffn_dim=64, decoder_layers=2)).save_pretrained(root, safe_serialization=True)
    rtdetr_image_processor_class()(size={"height": 64, "width": 64}).save_pretrained(root)
    return root


def make_dfine_checkpoint(root: Path) -> Path:
    import torch
    from transformers import DFineConfig, DFineForObjectDetection, RTDetrResNetConfig
    from coffee_ops.detector import rtdetr_image_processor_class
    torch.manual_seed(0)
    backbone = RTDetrResNetConfig(embedding_size=16, hidden_sizes=[16, 32, 64, 128], depths=[1, 1, 1, 1],
                                  layer_type="basic", out_indices=[2, 3, 4])
    DFineForObjectDetection(DFineConfig(
        backbone_config=backbone, num_labels=3, num_queries=10, num_denoising=4,
        encoder_hidden_dim=32, encoder_in_channels=[32, 64, 128], encoder_attention_heads=4, encoder_ffn_dim=64,
        encoder_layers=1, decoder_in_channels=[32, 32, 32], d_model=32, decoder_attention_heads=4,
        decoder_ffn_dim=64, decoder_layers=2, decoder_n_points=[3, 6, 3])).save_pretrained(
            root, safe_serialization=True)
    rtdetr_image_processor_class()(size={"height": 64, "width": 64}).save_pretrained(root)
    return root


@unittest.skipUnless(HAS, "Optional RT-DETR backend is not installed")
class TrainingScript(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = make_dataset(self.root)
        self.checkpoint = make_checkpoint(self.root / "base")
        (self.root / "none.json").write_text('{"images": []}')

    def run_training(self, name, epochs, *extra):
        from scripts.train_rtdetr import main
        return main(["--data", str(self.data), "--checkpoint", str(self.checkpoint), "--output", str(self.root / name),
                     "--device", "cpu", "--image-size", "64", "--epochs", str(epochs), "--batch", "2",
                     "--accumulation", "2", "--minimum-examples", "1", "--freeze", "backbone",
                     "--benchmark-manifest", str(self.root / "none.json"), *extra])

    def weights(self, name):
        import torch
        return torch.load(self.root / name / "last.pt", weights_only=True)["model"]

    def test_resume_reproduces_an_uninterrupted_run_and_frozen_layers_do_not_move(self):
        import torch
        from transformers import RTDetrV2ForObjectDetection
        self.assertEqual(self.run_training("straight", 2), 0)
        self.run_training("parts", 1)
        self.run_training("parts", 2, "--resume")
        straight, parts = self.weights("straight"), self.weights("parts")
        self.assertTrue(all(torch.equal(straight[k], parts[k]) for k in straight))
        base = RTDetrV2ForObjectDetection.from_pretrained(self.checkpoint).state_dict()
        backbone = [k for k in base if k.startswith("model.backbone.")]
        self.assertTrue(backbone)
        self.assertTrue(all(torch.equal(base[k], straight[k]) for k in backbone))
        self.assertTrue(any(not torch.equal(base[k], straight[k]) for k in base
                            if k.startswith("model.decoder.") and k in straight and base[k].shape == straight[k].shape))
        manifest = json.loads((self.root / "straight/run.json").read_text())
        self.assertEqual(len(manifest["history"]), 2)
        self.assertEqual(manifest["settings"]["seed"], 42)
        self.assertEqual(manifest["learning_rates"], {"backbone": None, "head": 1e-4})
        self.assertFalse(manifest["test_split_used"])
        self.assertTrue((self.root / "straight/best/model.safetensors").is_file())
        with self.assertRaisesRegex(ValueError, "settings"):
            self.run_training("parts", 3, "--resume", "--head-lr", "0.001")
        with self.assertRaises(FileExistsError):
            self.run_training("straight", 2)
        (self.root / "0.txt").write_text("0 0.5 0.5 0.2 0.2\n")
        with self.assertRaisesRegex(ValueError, "settings"):
            self.run_training("parts", 3, "--resume")

    def test_a_dfine_checkpoint_can_be_fine_tuned(self):
        self.checkpoint = make_dfine_checkpoint(self.root / "dfine")
        self.assertEqual(self.run_training("dfine-run", 1), 0)
        self.assertTrue((self.root / "dfine-run/best/model.safetensors").is_file())
        # Newer transformers would otherwise download Hub code when validation switches to eval().
        self.assertEqual(os.environ.get("USE_HUB_KERNELS"), "NO")

    def test_separate_rates_and_benchmark_photos_are_refused(self):
        self.run_training("rates", 1, "--freeze", "none", "--backbone-lr", "0.00002", "--head-lr", "0.0002")
        manifest = json.loads((self.root / "rates/run.json").read_text())
        self.assertEqual(manifest["learning_rates"], {"backbone": 2e-5, "head": 2e-4})
        from coffee_ops.schema import file_hash
        benchmark = self.root / "benchmark.json"
        benchmark.write_text(json.dumps({"images": [{"sha256": file_hash(str(self.root / "0.png"))}]}))
        with self.assertRaisesRegex(ValueError, "benchmark"):
            self.run_training("leak", 1, "--benchmark-manifest", str(benchmark))
        self.assertFalse((self.root / "leak").exists())
        (self.root / "none.json").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "benchmark"):
            self.run_training("unchecked", 1)

    def test_augmentation_moves_boxes_with_the_pixels(self):
        from PIL import Image
        from random import Random
        from scripts.train_rtdetr import augment
        pixels = np.zeros((100, 200, 3), dtype=np.uint8)
        pixels[20:60, 30:70] = 255
        for seed in range(40):
            image, boxes, labels = augment(Image.fromarray(pixels), [[30, 20, 70, 60]], [0], Random(seed))
            for x1, y1, x2, y2 in boxes:
                inside = np.asarray(image)[int(y1) + 2:int(y2) - 2, int(x1) + 2:int(x2) - 2]
                self.assertGreater(inside.mean(), np.asarray(image).mean() + 30, seed)
            self.assertEqual(len(boxes), len(labels))


if __name__ == "__main__":
    unittest.main()
