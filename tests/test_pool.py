"""Isolate pools provided by throng 0.0.13."""

from pathlib import Path
from threading import Barrier

import pytest

from throng_wasm import WasmIsolate, WasmIsolateDestroyedError, WasmManager, WasmRuntime


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_runs_commands_in_both_modes(tmp_path: Path, wasm_home: Path, reuse: bool) -> None:
    """Every submitted command completes in both isolate reuse modes."""
    (wasm_home / 'python.wasm').write_text('(module (func (export "_start")))')
    manager = WasmManager(tmp_path, runtime=WasmRuntime(wasm_home))
    pool = manager.pool(size=2, reuse=reuse)
    try:
        results = [future.wait()[0] for future in (pool.run('python') for _ in range(3))]
        assert all(result.success for result in results)
    finally:
        pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_executes_commands_in_parallel(
    tmp_path: Path, wasm_home: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool,
) -> None:
    """Two workers reach the guest barrier together, proving commands are not serialized."""
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "sched_yield" (func $ready (result i32)))
      (memory (export "memory") 1)
      (func (export "_start") (drop (call $ready))))''')
    runtime = WasmRuntime(wasm_home)
    runtime._load()
    barrier = Barrier(2)

    def synchronize(*_args):
        barrier.wait(timeout=5)

    monkeypatch.setattr('throng_wasm.wasi.MemoryWasi.w_sched_yield', synchronize)
    manager = WasmManager(tmp_path, runtime=runtime)
    pool = manager.pool(size=2, reuse=reuse)
    try:
        # Both guests must reach sched_yield before either can finish. A shared
        # runtime lock would make the first one time out at the barrier.
        futures = [pool.run('python'), pool.run('python')]
        assert all(future.wait()[0].success for future in futures)
    finally:
        pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_uses_prepared_state_and_bulk_runner(
    tmp_path: Path, wasm_home: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool,
) -> None:
    """A pool accepts prepared state and preserves command batches in `run_many`."""
    (wasm_home / 'python.wasm').write_text('(module (func (export "_start")))')
    manager = WasmManager(tmp_path, runtime=WasmRuntime(wasm_home))
    state = manager.read()
    monkeypatch.setattr(manager, 'read', lambda **_kwargs: pytest.fail('Pool read a snapshot despite state'))
    with manager.pool(size=2, reuse=reuse, state=state) as pool:
        batches = list(pool.run_many(['python', ['python', 'python'], 'python']))
    assert [len(batch) for batch in batches] == [1, 2, 1]
    assert all(result.success for batch in batches for result in batch)


def test_pool_raises_after_infrastructure_retry_exhaustion(
    tmp_path: Path, wasm_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistent infrastructure failure reaches the caller after pool retries are exhausted."""
    (wasm_home / 'python.wasm').write_text('(module (func (export "_start")))')
    manager = WasmManager(tmp_path, runtime=WasmRuntime(wasm_home))

    def broken(_self, *_args, **_kwargs):
        raise WasmIsolateDestroyedError

    monkeypatch.setattr(WasmIsolate, 'run', broken)
    pool = manager.pool(size=1, reuse=True, infrastructure_retries=1)
    try:
        with pytest.raises(WasmIsolateDestroyedError):
            pool.run('python').wait()
    finally:
        pool.kill()


@pytest.mark.parametrize('reuse', [True, False])
def test_pool_recreates_isolate_after_infrastructure_error(
    tmp_path: Path, wasm_home: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool,
) -> None:
    """One infrastructure failure makes the pool recreate the isolate and retry successfully."""
    (wasm_home / 'python.wasm').write_text('(module (func (export "_start")))')
    manager = WasmManager(tmp_path, runtime=WasmRuntime(wasm_home))
    identities = []
    original = WasmIsolate.run

    def flaky(_self, *args, **kwargs):
        identities.append(_self.get_id())
        if len(identities) == 1:
            raise WasmIsolateDestroyedError
        return original(_self, *args, **kwargs)

    monkeypatch.setattr(WasmIsolate, 'run', flaky)
    pool = manager.pool(size=1, reuse=reuse, infrastructure_retries=1)
    try:
        assert pool.run('python').wait()[0].success
        assert len(set(identities)) == 2
    finally:
        pool.kill()


@pytest.mark.parametrize(('size', 'retries', 'message'), [
    (0, 1, 'size'),
    (1, 0, 'infrastructure_retries'),
])
def test_pool_rejects_invalid_sizes_and_retries(tmp_path: Path, size: int, retries: int, message: str) -> None:
    """Pool construction rejects invalid worker counts and retry budgets."""
    manager = WasmManager(tmp_path, runtime=WasmRuntime())
    with pytest.raises(ValueError, match=message):
        manager.pool(size=size, reuse=True, infrastructure_retries=retries)
