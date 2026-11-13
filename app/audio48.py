"""48 kHz 専用モデルのローカル推論。配布元の推論コードとライセンスは各 runtime に同梱。"""
import json
from pathlib import Path

import numpy as np
import torch
from safetensors import safe_open
from safetensors.torch import load_file
from scipy.signal import get_window

from i18n import LocalizedRuntimeError, LocalizedValueError, Status

RATE = 48000


def load_model(model_id, device):
    from model_downloads import verified_checkpoint

    path = verified_checkpoint(model_id)
    if model_id == "subroformer":
        import yaml
        from subroformer_runtime.model import SBRoformer

        config = Path(__file__).with_name("subroformer_runtime") / "base.yaml"
        params = yaml.safe_load(config.read_text(encoding="utf-8"))["model"]
        params.pop("name")
        model = SBRoformer(**params)
    elif model_id == "inworld_voice":
        from inworld_runtime.model import VoiceIsolatorConfig, VoiceIsolatorNetwork

        with safe_open(str(path), framework="pt") as f:
            config = VoiceIsolatorConfig.from_dict(json.loads(f.metadata()["config"]))
        model = VoiceIsolatorNetwork(config)
    else:
        raise LocalizedValueError("error.unsupported_48k_model", "未対応の48 kHzモデルです")
    model.load_state_dict(load_file(str(path)), strict=True)
    return model.eval().to(device)


@torch.inference_mode()
def music(model, audio, quality, device, progress):
    """公式の2秒窓・Hamming加重平均。最終窓だけゼロ詰めする。"""
    size = 2 * RATE
    step = size // {"fast": 2, "standard": 4, "high": 8}[quality]
    length = audio.shape[1]
    window = get_window("hamming", size).astype(np.float32)
    # 配布元の学習時の順序。UIのドラムとベースの並びとは異なる。
    names = ("vocals", "bass", "drums", "other")
    stems = np.zeros((4, 2, length), dtype=np.float32)
    weights = np.zeros(length, dtype=np.float32)
    count = 1 + (max(0, length - size) + step - 1) // step
    for index in range(count):
        start = index * step
        end = min(length, start + size)
        n = end - start
        chunk = torch.from_numpy(audio[:, start:end]).to(device)
        if n < size:
            chunk = torch.nn.functional.pad(chunk, (0, size - n))
        prediction = model(chunk.unsqueeze(0))[0].float().cpu().numpy()
        if prediction.shape != (4, 2, size):
            raise LocalizedRuntimeError("error.subroformer_bad_output", "SubRoformerの出力形状が不正です")
        stems[..., start:end] += prediction[..., :n] * window[:n]
        weights[start:end] += window[:n]
        if progress:
            progress(int(95 * (index + 1) / count), Status(
                "status.separating_subroformer",
                "SubRoformer で分離中 ({done}/{total})",
                done=index + 1, total=count))
    stems /= weights
    return dict(zip(names, stems))


@torch.inference_mode()
def voice(model, audio, quality, device, progress=None):
    """モノラルの前景音声を推定。標準は配布元の窓とパス数を使う。"""
    mono = torch.from_numpy(audio.mean(axis=0)).to(device)
    chunk, overlap = model.default_window()
    overlap = {"fast": overlap / 2, "standard": overlap, "high": chunk / 2}[quality]
    passes = model.config.offline_passes

    def report(done, total):
        if progress:
            progress(int(95 * (i + done / total) / passes), Status(
                "status.isolating_voice",
                "話し声を抽出中 ({done}/{total})",
                done=done, total=total))

    for i in range(passes):
        mono = model.enhance(mono, chunk_seconds=chunk, overlap_seconds=overlap, progress=report)
    result = mono.float().cpu().numpy()[None, :]
    if result.shape[1] != audio.shape[1] or not np.isfinite(result).all():
        raise LocalizedRuntimeError("error.inworld_bad_output", "Inworld Voice Isolatorの出力が不正です")
    return result
