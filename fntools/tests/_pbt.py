"""纯标准库确定性属性测试引擎（支持生成、缩减与复现种子）。"""

from __future__ import annotations

import random
import string
from typing import Any, Callable

DEFAULT_TRIALS = 60
DEFAULT_SEED = 20261206


class PropertyFailure(AssertionError):
    pass


def shrink_value(val: Any) -> list[Any]:
    if isinstance(val, bool):
        return [False] if val else []
    if isinstance(val, int):
        if val == 0:
            return []
        cands = [0, val // 2, val - 1 if val > 0 else val + 1]
        return [c for c in cands if c != val]
    if isinstance(val, (str, bytes)):
        n = len(val)
        if n == 0:
            return []
        return [val[:0], val[: n // 2], val[n // 2 :], val[:-1], val[1:]]
    if isinstance(val, list):
        n = len(val)
        if n == 0:
            return []
        return [[], val[: n // 2], val[n // 2 :], val[:-1]]
    if isinstance(val, tuple):
        return [tuple(s) for s in shrink_value(list(val))]
    return []


def forall(
    *generators: Callable[[random.Random], Any],
    trials: int = DEFAULT_TRIALS,
    seed: int = DEFAULT_SEED,
):
    """属性测试装饰器：运行多轮随机输入并在失败时自动缩减最小反例。"""
    def decorator(fn: Callable[..., None]) -> Callable[..., None]:
        def wrapped(self, *extra_args, **extra_kwargs):
            rng = random.Random(seed)
            for trial in range(trials):
                sample = tuple(gen(rng) for gen in generators)
                try:
                    fn(self, *sample, *extra_args, **extra_kwargs)
                except Exception as exc:
                    best = sample
                    best_err = exc
                    for _ in range(30):
                        improved = False
                        for idx, val in enumerate(best):
                            for cand in shrink_value(val):
                                nxt = best[:idx] + (cand,) + best[idx + 1 :]
                                try:
                                    fn(self, *nxt, *extra_args, **extra_kwargs)
                                except Exception as sub_exc:
                                    best, best_err, improved = nxt, sub_exc, True
                                    break
                            if improved:
                                break
                        if not improved:
                            break
                    raise PropertyFailure(
                        f"{fn.__name__} failed (seed={seed}, trial={trial}, shrunk={best!r}): "
                        f"{type(best_err).__name__}: {best_err}"
                    ) from best_err
        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped
    return decorator


# ---- 常用生成器 -------------------------------------------------------------
def gen_text(min_len: int = 0, max_len: int = 32, *, alphabet: str | None = None):
    chars = alphabet or (string.ascii_letters + string.digits + "-_./:@?&# \t\r\n中文²１０")

    def _gen(rng: random.Random) -> str:
        n = rng.randint(min_len, max_len)
        return "".join(rng.choice(chars) for _ in range(n))
    return _gen


def gen_ascii_slug(min_len: int = 1, max_len: int = 24):
    chars = string.ascii_lowercase + string.digits + "-_"

    def _gen(rng: random.Random) -> str:
        first = rng.choice(string.ascii_lowercase + string.digits)
        rest = "".join(rng.choice(chars) for _ in range(rng.randint(max(0, min_len - 1), max_len - 1)))
        return first + rest
    return _gen


def gen_bytes(min_len: int = 0, max_len: int = 128):
    def _gen(rng: random.Random) -> bytes:
        n = rng.randint(min_len, max_len)
        return rng.randbytes(n)
    return _gen


def gen_int(lo: int, hi: int):
    def _gen(rng: random.Random) -> int:
        return rng.randint(lo, hi)
    return _gen


def gen_choice(items: tuple | list):
    seq = tuple(items)

    def _gen(rng: random.Random) -> Any:
        return rng.choice(seq)
    return _gen
