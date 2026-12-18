"""モデル未取得の環境でも、モード、時間軸、修復、オフライン制約を検証する。"""
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf
import torch
from fastapi import UploadFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import audio48
import model_downloads
import separator
import server
import soundsep_control


class Audio48Tests(unittest.TestCase):
    def test_modes_and_defaults(self):
        for mode, model, expected in [
            ("music4", None, ["vocals", "drums", "bass", "other"]),
            ("speech", None, ["dialog", "background"]),
            ("vocals", "subroformer", ["vocals", "instrumental"]),
        ]:
            key, specs = separator.validate_request(mode, model)
            self.assertEqual(separator.model_rate(key), 48000)
            self.assertEqual([s["name"] for s in specs], expected)
        with self.assertRaises(ValueError):
            separator.validate_request("music", "subroformer")
        with self.assertRaises(ValueError):
            separator.validate_request("speech", None, ["music"])

    def test_missing_or_corrupt_weights_do_not_trigger_download(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parents[1] / "output") as tmp:
            path = Path(tmp) / "bad.safetensors"
            spec = model_downloads._file(path, "https://example.test", sha256="0" * 64, size=3)
            group = model_downloads._group("subroformer", "SubRoformer", "", [spec])
            with patch.object(model_downloads, "_groups", return_value=[group]), patch("urllib.request.urlopen") as fetch:
                with self.assertRaisesRegex(RuntimeError, "AIモデルの管理"):
                    audio48.load_model("subroformer", "cpu")
                path.write_bytes(b"bad")
                with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                    audio48.load_model("subroformer", "cpu")
                fetch.assert_not_called()

    def test_window_edges_and_stem_order(self):
        x = np.ones((2, 111111), np.float32)

        def predict(chunk):
            return torch.stack([chunk * k for k in (1, 2, 3, 4)], dim=1)

        for quality in ("fast", "standard", "high"):
            parts = audio48.music(predict, x, quality, "cpu", None)
            for k, key in enumerate(("vocals", "bass", "drums", "other"), 1):
                np.testing.assert_allclose(parts[key], x * k, atol=1e-6)

    def test_pairs_fit_legacy_rate_and_preserve_stereo_difference(self):
        x = np.random.default_rng(1).normal(0, .1, (2, 33333)).astype("f")
        engine = separator.Engine()
        with patch.object(engine, "_get_48k"), \
                patch("audio48.voice", side_effect=lambda m, a, *_: a.mean(0, keepdims=True)), \
                patch("audio48.music", side_effect=lambda m, a, *_: {"vocals": a * .3}):
            for mode, key in (("speech", "inworld_voice"), ("vocals", "subroformer")):
                parts = engine.separate(x, mode, model_id=key)
                np.testing.assert_allclose(sum(parts.values()), x, atol=1e-7)
                if mode == "speech":
                    np.testing.assert_array_equal(parts["dialog"][0], parts["dialog"][1])

    def test_voice_repair_preserves_sample_count_rate_and_channels(self):
        x = np.ones((22223, 2), dtype="f") * .125
        payload = io.BytesIO()
        sf.write(payload, x, 44100, format="WAV", subtype="FLOAT")
        payload.seek(0)
        with patch.object(server, "require_downloaded_models") as require, \
                patch.object(server.engine, "isolate_voice", side_effect=lambda audio: audio[:1]) as isolate:
            response = server.apply_effect(file=UploadFile(payload, filename="voice.wav"), effect="inworld_voice")
        require.assert_called_once_with("inworld_voice")
        self.assertEqual(isolate.call_args.args[0].shape, (2, 24189))
        result, sr = sf.read(io.BytesIO(response.body), always_2d=True)
        self.assertEqual((result.shape, sr), (x.shape, 44100))
        np.testing.assert_array_equal(result[:, 0], result[:, 1])

    def test_cli_native_residual_and_selected_stems(self):
        samples = np.random.default_rng(2).normal(0, .1, (33991, 2)).astype("f")
        with tempfile.TemporaryDirectory(dir=Path(__file__).parents[1] / "output") as tmp, \
                patch.object(separator.Engine, "_get_48k"), \
                patch("audio48.voice", side_effect=lambda m, a, *_: a.mean(0, keepdims=True)), \
                patch("audio48.music", side_effect=lambda m, a, *_: {
                    name: a * .2 for name in ("vocals", "drums", "bass", "other")}):
            src = Path(tmp) / "input.wav"
            sf.write(src, samples, 44100, subtype="FLOAT")
            for mode, key, second in (("speech", "inworld_voice", "background"),
                                      ("vocals", "subroformer", "instrumental"),
                                      ("music4", "subroformer", "other")):
                out = Path(tmp) / mode
                report = soundsep_control.separate(src, out, mode=mode, model_id=key, exact=mode == "music4")
                self.assertEqual(report["model_rate"], 48000)
                parts = {p.stem: sf.read(p, dtype="float32")[0] for p in out.glob("*.wav")}
                np.testing.assert_allclose(sum(parts.values()), samples, atol=1e-7)
                if mode != "music4":
                    single = out / "single"
                    soundsep_control.separate(src, single, mode=mode, model_id=key, stems=[second])
                    self.assertEqual([p.stem for p in single.glob("*.wav")], [second])
                    np.testing.assert_array_equal(sf.read(single / (second + ".wav"))[0], parts[second])

    @unittest.skipUnless(torch.cuda.is_available(), "CUDAが必要")
    def test_real_models_when_downloaded(self):
        ready = {g["id"] for g in model_downloads.catalog() if g["downloaded"]}
        if not {"inworld_voice", "subroformer"} <= ready:
            self.skipTest("ローカルに取得済みの2モデルが必要")
        x = (.15 * np.sin(2 * np.pi * 55 * np.arange(48001) / 48000))[None].astype("f")
        engine = separator.Engine()
        with patch("urllib.request.urlopen") as fetch:
            music = engine.separate(x, "music4", sample_rate=48000)
            self.assertGreater(np.std(music["bass"]), np.std(music["drums"]))
            speech = engine.separate(x, "speech", sample_rate=48000)
            np.testing.assert_allclose(sum(speech.values()), x, atol=1e-7)
            self.assertTrue(all(y.shape == x.shape and np.isfinite(y).all()
                                for y in [*music.values(), *speech.values()]))
            self.assertTrue(engine.release_models())
            fetch.assert_not_called()
