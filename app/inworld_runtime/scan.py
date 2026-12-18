# Copyright 2026 Inworld AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# Sound Separator による変更: PyTorch の標準演算による推論処理だけを収録。
import torch

BLOCK = 64
# A block's prepared factors take rows x frames x channels x states floats.
# The band scan's rows are every frame of a window, so a full block would take
# gigabytes; blocks shrink to keep each factor under this many bytes.
BLOCK_BYTES = 1 << 28


def selective_scan(
    u: torch.Tensor,
    delta: torch.Tensor,
    a: torch.Tensor,
    b: torch.Tensor,
    c: torch.Tensor,
    d: torch.Tensor,
    z: torch.Tensor | None = None,
    state: torch.Tensor | None = None,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Runs the scan over ``u`` and returns its output and final state.

    Args:
        u: Inputs [batch, frames, channels].
        delta: Step sizes [batch, frames, channels], already positive.
        a: State decay rates [channels, state], negative.
        b: Input projections [batch, frames, state].
        c: Output projections [batch, frames, state].
        d: Skip gains [channels].
        z: Optional gate [batch, frames, channels]; the output is multiplied
            by its SiLU.
        state: The state [batch, channels, state] carried in, zeros when
            None.

    Returns:
        The output [batch, frames, channels] in float32 and the state after
        the last frame.
    """
    u, delta, b, c = (t.float() for t in (u, delta, b, c))
    a, d = a.float(), d.float()
    batch, frames, channels = u.shape
    h = (u.new_zeros(batch, channels, a.shape[-1])
         if state is None else state.float().clone())
    block = max(1, min(BLOCK, BLOCK_BYTES // max(1, h.numel() * 4)))
    # Autograd keeps every frame's state, so the state is only updated in
    # place when no gradient flows through it.
    in_place = not (torch.is_grad_enabled() and
                    any(t.requires_grad for t in (u, delta, a, b, h)))
    outputs = []
    for start in range(0, frames, block):
        stop = min(start + block, frames)
        step = delta[:, start:stop]
        decay = torch.exp(step[..., None] * a)
        driven = (step * u[:, start:stop])[..., None] * b[:, start:stop,
                                                          None, :]
        readout = c[:, start:stop, None, :]
        for t in range(stop - start):
            if in_place:
                h.mul_(decay[:, t]).add_(driven[:, t])
            else:
                h = decay[:, t] * h + driven[:, t]
            outputs.append((h * readout[:, t]).sum(-1))
    y = torch.stack(outputs, 1) + u * d
    if z is not None:
        y = y * torch.nn.functional.silu(z.float())
    return y, h
