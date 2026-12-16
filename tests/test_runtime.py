import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Any, List, Optional, Tuple, Type

import pytest
import wasmtime
from cantok import SimpleToken
from locklib import LockTraceWrapper

from throng_wasm import WasmRuntime, runtime as runtime_module
from throng_wasm.memory import MemoryPath
from throng_wasm.runtime import command_arguments
from throng_wasm.state import restore, snapshot
from throng_wasm.wasi import MemoryWasi


@pytest.mark.parametrize(('command', 'expected'), [
    ('python -c "print(1)"', ['-c', 'print(1)']),
    ('python3 "a b.py" ";"', ['a b.py', ';']),
    ('python --version', ['--version']),
    ('mypy a.py', ['-m', 'mypy', 'a.py']),
    ('pyflakes a.py', ['-m', 'pyflakes', 'a.py']),
    ('flake8 a.py', ['-m', 'flake8', 'a.py']),
    ('pycodestyle a.py', ['-m', 'pycodestyle', 'a.py']),
])
def test_commands(command: str, expected: list) -> None:
    assert command_arguments(command) == expected


@pytest.mark.parametrize('command', ['', '   ', 'sh -c ls', 'ruff check .', 'python "'])
def test_bad_commands(command: str) -> None:
    with pytest.raises(ValueError, match=r"empty|Unsupported|Ruff|quotation"):
        command_arguments(command)


def test_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv('THRONG_WASM_HOME', raising=False)
    monkeypatch.setenv('THRONG_WASM_CACHE', str(tmp_path / 'cache'))
    monkeypatch.delenv('THRONG_WASM_PACKAGES', raising=False)
    runtime = WasmRuntime.from_environment()
    assert runtime.home is None
    assert runtime.packages == ()
    assert not (tmp_path / 'cache').exists()
    monkeypatch.setenv('THRONG_WASM_PACKAGES', '')
    assert WasmRuntime.from_environment().packages == ()
    monkeypatch.setenv('THRONG_WASM_PACKAGES', str(tmp_path))
    assert WasmRuntime.from_environment().packages == (tmp_path,)
    monkeypatch.setenv('THRONG_WASM_HOME', str(tmp_path))
    monkeypatch.delenv('THRONG_WASM_PACKAGES', raising=False)
    assert WasmRuntime.from_environment().packages == ()
    monkeypatch.setenv('THRONG_WASM_PACKAGES', str(tmp_path))
    assert WasmRuntime.from_environment().packages == (tmp_path,)


def test_invalid_config(wasm_home: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='positive'):
        WasmRuntime(wasm_home, memory_limit=0)
    runtime = WasmRuntime(wasm_home / 'missing')
    with pytest.raises(FileNotFoundError, match='library directory'):
        runtime.run([], MemoryPath(), SimpleToken(), Event())
    runtime = WasmRuntime(wasm_home, packages=[tmp_path / 'missing'])
    with pytest.raises(NotADirectoryError):
        runtime.run([], MemoryPath(), SimpleToken(), Event())
    runtime = WasmRuntime(wasm_home)
    with pytest.raises(FileNotFoundError):
        runtime.run([], MemoryPath(), SimpleToken(), Event())
    (wasm_home / 'python.wasm').write_bytes(b'not wasm')
    with pytest.raises(wasmtime.WasmtimeError):
        runtime.run([], MemoryPath(), SimpleToken(), Event())


def test_fresh_memory_and_outputs(wasm_home: Path, tmp_path: Path) -> None:
    (wasm_home / 'python.wasm').write_text(r'''
    (module
      (import "wasi_snapshot_preview1" "fd_write" (func $write (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 16) "hello\ff")
      (func (export "_start")
        (i32.store (i32.const 0) (i32.const 16))
        (i32.store (i32.const 4) (i32.const 6))
        (drop (call $write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))
        (drop (call $write (i32.const 2) (i32.const 0) (i32.const 1) (i32.const 8)))
        (i32.store (i32.const 16) (i32.const 0))))
    ''')
    runtime = WasmRuntime(wasm_home, packages=[tmp_path])
    first = runtime.run([], MemoryPath(), SimpleToken(), Event(), packages=[restore(snapshot(tmp_path))], scripts=MemoryPath())
    second = runtime.run([], MemoryPath(), SimpleToken(), Event(), packages=[restore(snapshot(tmp_path))], scripts=MemoryPath())
    assert first == second
    assert first.success
    assert first.returncode == 0
    assert first.stdout == 'hello\ufffd'
    assert first.stderr == 'hello\ufffd'


@pytest.mark.parametrize(('body', 'code'), [('unreachable', 1), ('', 0)])
def test_trap_and_success(wasm_home: Path, body: str, code: int) -> None:
    (wasm_home / 'python.wasm').write_text(f'(module (func (export "_start") {body}))')
    result = WasmRuntime(wasm_home).run([], MemoryPath(), SimpleToken(), Event())
    assert result.returncode == code
    assert result.success == (code == 0)
    assert bool(result.stderr) == bool(code)


def test_exit(wasm_home: Path) -> None:
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
      (memory (export "memory") 1)
      (func (export "_start") (call $exit (i32.const 7))))''')
    result = WasmRuntime(wasm_home).run([], MemoryPath(), SimpleToken(), Event())
    assert result.returncode == 7
    assert not result.success


def test_bad_export(wasm_home: Path) -> None:
    (wasm_home / 'python.wasm').write_text('(module (memory (export "_start") 1))')
    with pytest.raises(TypeError, match='_start'):
        WasmRuntime(wasm_home).run([], MemoryPath(), SimpleToken(), Event())


def test_memory_limit(wasm_home: Path) -> None:
    (wasm_home / 'python.wasm').write_text('''(module
      (memory 1)
      (func (export "_start")
        (if (i32.ne (memory.grow (i32.const 1)) (i32.const -1)) (then unreachable))))''')
    result = WasmRuntime(wasm_home, memory_limit=65536, cache=False).run([], MemoryPath(), SimpleToken(), Event())
    assert result.success


def test_cancel_before_start(runtime: WasmRuntime) -> None:
    token = SimpleToken()
    token.cancel()
    result = runtime.run([], MemoryPath(), token, Event())
    assert result.returncode is None
    assert result.stdout is None
    assert result.killed_by_token
    stopped = Event()
    stopped.set()
    result = runtime.run([], MemoryPath(), SimpleToken(), stopped)
    assert not result.killed_by_token
    assert result.returncode is None


WASI_IMPORT_MODULE = '''(module
  (import "wasi_snapshot_preview1" "sched_yield" (func $ready (result i32)))
  (func (export "_start") (drop (call $ready))))'''


def _trace_linking(
    wasm_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: str = WASI_IMPORT_MODULE,
    error: Optional[Type[BaseException]] = None,
) -> Tuple[LockTraceWrapper, List[str], RLock]:
    """Trace one command's lock and linker operations, optionally expecting an error."""
    (wasm_home / 'python.wasm').write_text(module)
    lock = runtime_module._LINK_LOCK
    trace = LockTraceWrapper(lock)
    monkeypatch.setattr(runtime_module, '_LINK_LOCK', trace)
    calls: List[str] = []

    def trace_method(target: object, name: str, identifier: str) -> None:
        original = getattr(target, name)

        def traced(*args, **kwargs):
            calls.append(identifier)
            trace.notify(identifier)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, traced)

    trace_method(wasmtime.Linker, 'define_func', 'define-func')
    trace_method(wasmtime.Linker, 'define_wasi', 'define-wasi')
    # close() may run again on GC as a no-op; only _delete frees host functions.
    trace_method(wasmtime.Linker, '_delete', 'close-linker')
    trace_method(wasmtime.Linker, 'instantiate', 'instantiate')
    trace_method(WasmRuntime, '_prepare_wasi', 'prepare')
    trace_method(MemoryWasi, 'invoke', 'invoke')
    runtime = WasmRuntime(wasm_home)
    if error is None:
        assert runtime.run([], MemoryPath(), SimpleToken(), Event()).success
    else:
        with pytest.raises(error):
            runtime.run([], MemoryPath(), SimpleToken(), Event())
    return trace, calls, lock


def _lock_is_available(lock: RLock) -> bool:
    """Return whether another thread can acquire the lock without waiting."""
    outcomes: List[object] = []

    def probe() -> None:
        try:
            outcomes.append(lock.acquire(timeout=1))
            if outcomes[-1] is True:
                lock.release()
        except BaseException as exception:  # noqa: BLE001 -- checked by the caller
            outcomes.append(exception)

    thread = Thread(target=probe)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert len(outcomes) == 1
    assert not isinstance(outcomes[0], BaseException)
    return outcomes[0] is True


def test_link_lock_is_reentrant() -> None:
    """The owning thread can reacquire the link lock, as GC finalization may require."""
    lock = runtime_module._LINK_LOCK
    assert lock.acquire(timeout=1)
    reentered = False
    try:
        reentered = lock.acquire(timeout=1)
    finally:
        lock.release()
        if reentered:
            lock.release()
    assert reentered


def test_linking_and_finalization_are_locked(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Host-function linking and linker finalization occur under the lock, which is then released."""
    trace, calls, lock = _trace_linking(wasm_home, monkeypatch)
    assert {'define-func', 'close-linker'} <= set(calls)
    assert trace.was_event_locked('define-func')
    assert trace.was_event_locked('close-linker')
    assert _lock_is_available(lock)


def test_link_lock_is_released_when_linking_fails(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed link finalizes the linker under the lock and leaves it available."""
    trace, calls, lock = _trace_linking(
        wasm_home,
        monkeypatch,
        module='(module (import "env" "boom" (func)))',
        error=ValueError,
    )
    assert 'close-linker' in calls
    assert trace.was_event_locked('close-linker')
    assert _lock_is_available(lock)


def test_execution_and_preparation_are_not_locked(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Preparation, WASI definition, instantiation and guest callbacks remain outside the lock."""
    trace, calls, _ = _trace_linking(wasm_home, monkeypatch)
    for identifier in ('prepare', 'define-wasi', 'instantiate', 'invoke'):
        assert identifier in calls
        assert trace.was_event_locked(identifier, raise_exception=False) is False


def test_load_without_artifact_is_reported(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader that completes without producing an artifact fails loudly instead of running a command."""
    runtime = WasmRuntime(wasm_home)
    monkeypatch.setattr(runtime, '_load', lambda: None)
    with pytest.raises(RuntimeError, match='was not prepared'):
        runtime.run([], MemoryPath(), SimpleToken(), Event())
    assert runtime._loading is None


def test_module_deserialization_failure_closes_engine(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed module deserialization still closes its engine and leaves the runtime usable."""
    (wasm_home / 'python.wasm').write_text('(module (func (export "_start")))')
    runtime = WasmRuntime(wasm_home)
    runtime._load()
    closed = []
    with monkeypatch.context() as patch:
        engine: Any = wasmtime.Engine(wasmtime.Config())
        close = engine.close

        def record_close():
            closed.append(True)
            return close()

        def broken(*_args: object, **_kwargs: object) -> None:
            raise OSError('broken artifact')

        engine.close = record_close
        patch.setattr(runtime, '_new_engine', lambda: engine)
        patch.setattr(wasmtime.Module, 'deserialize', broken)
        with pytest.raises(OSError, match='broken artifact'):
            runtime.run([], MemoryPath(), SimpleToken(), Event())
    assert closed == [True]
    assert runtime.run([], MemoryPath(), SimpleToken(), Event()).success


def test_cancel_loop_and_reuse(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "sched_yield" (func $ready (result i32)))
      (memory (export "memory") 1)
      (func (export "_start") (drop (call $ready)) (loop $spin br $spin)))''')
    runtime = WasmRuntime(wasm_home)
    engines = []
    new_engine = runtime._new_engine

    def record_engine():
        engine = new_engine()
        engines.append(engine)
        return engine

    monkeypatch.setattr(runtime, '_new_engine', record_engine)
    runtime._load()
    assert runtime._artifact is not None
    started = Event()
    monkeypatch.setattr('throng_wasm.wasi.MemoryWasi.w_sched_yield', lambda *_a: started.set())
    # A second invocation must get a fresh engine and epoch after the first trap.
    with ThreadPoolExecutor(max_workers=1) as executor:
        for _ in range(2):
            started.clear()
            token = SimpleToken()
            pending = executor.submit(runtime.run, [], MemoryPath(), token, Event())
            try:
                assert started.wait(5)
                token.cancel()
                result = pending.result(timeout=5)
                assert result.returncode == 130
                assert result.killed_by_token
                assert not result.success
            finally:
                token.cancel()
                if not pending.done() and engines:
                    engines[-1].increment_epoch()


def test_stop_running(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "sched_yield" (func $ready (result i32)))
      (memory (export "memory") 1)
      (func (export "_start") (drop (call $ready)) (loop $spin br $spin)))''')
    runtime = WasmRuntime(wasm_home)
    runtime._load()
    stopped, started = Event(), Event()

    def signal_start(*_args):
        started.set()

    monkeypatch.setattr('throng_wasm.wasi.MemoryWasi.w_sched_yield', signal_start)
    with ThreadPoolExecutor() as executor:
        future = executor.submit(runtime.run, [], MemoryPath(), SimpleToken(), stopped)
        assert started.wait(5)
        stopped.set()
        result = future.result(timeout=5)
    assert result.returncode == 130
    assert not result.killed_by_token


def test_cancelling_one_command_does_not_cancel_concurrent_command(wasm_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling one spinning command leaves another concurrent command on the same runtime unaffected."""
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "args_sizes_get" (func $args (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "_start")
        (drop (call $args (i32.const 0) (i32.const 4)))
        (if (i32.gt_u (i32.load (i32.const 0)) (i32.const 1))
            (then (loop $spin br $spin)))))''')
    runtime = WasmRuntime(wasm_home)
    runtime._load()
    started = Event()
    execute = runtime._execute

    def signal_start(*args, **kwargs):
        started.set()
        return execute(*args, **kwargs)

    monkeypatch.setattr(runtime, '_execute', signal_start)
    token = SimpleToken()
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(runtime.run, ['spin'], MemoryPath(), token, Event())
        assert started.wait(5)
        second = executor.submit(runtime.run, [], MemoryPath(), SimpleToken(), Event())
        # Commands sharing one runtime have independent engines, so the second
        # command runs while the first one is still spinning.
        assert second.result(timeout=5).success
        assert not first.done()
        token.cancel()
        assert first.result(timeout=5).killed_by_token



def test_disk_cache_is_rejected(wasm_home: Path) -> None:
    with pytest.raises(ValueError, match='Disk compilation caches are disabled'):
        WasmRuntime(wasm_home, cache=True)


def test_parallel_runtimes_exit_independently(wasm_home: Path) -> None:
    (wasm_home / 'python.wasm').write_text('''(module
      (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
      (memory (export "memory") 1)
      (func (export "_start") (call $exit (i32.const 9))))''')
    runtimes = [WasmRuntime(wasm_home), WasmRuntime(wasm_home)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda runtime: runtime.run([], MemoryPath(), SimpleToken(), Event()), runtimes))
    assert [result.returncode for result in results] == [9, 9]


def test_cli_does_not_expand_shell_syntax() -> None:
    assert command_arguments('python script.py "" "$HOME" "$(echo boom)" "*" ";" "|" ">"') == [
        'script.py', '', '$HOME', '$(echo boom)', '*', ';', '|', '>',
    ]


def test_environment_preserves_package_order_and_skips_empty_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = tmp_path / 'one', tmp_path / 'two'
    monkeypatch.setenv('THRONG_WASM_PACKAGES', os.pathsep.join(['', str(first), '', str(second), '']))
    assert WasmRuntime.from_environment().packages == (first, second)


@pytest.mark.parametrize('source', ['(module)', '(module (memory 2) (func (export "_start")))'])
def test_instantiation_failure_releases_runtime_mutex(wasm_home: Path, source: str) -> None:
    (wasm_home / 'python.wasm').write_text(source)
    runtime = WasmRuntime(wasm_home, memory_limit=65536)
    for _ in range(2):
        with pytest.raises((KeyError, wasmtime.WasmtimeError)):
            runtime.run([], MemoryPath(), SimpleToken(), Event())
        assert runtime.lock.acquire(blocking=False)
        runtime.lock.release()


@pytest.mark.parametrize(('source', 'exception'), [
    ('(module (func (export "_start")))', None),
    ('(module (func (export "_start") unreachable))', None),
    ('(module (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32))) (memory (export "memory") 1) (func (export "_start") (call $exit (i32.const 7))))', None),
    ('(module)', KeyError),
    ('(module (memory (export "_start") 1))', TypeError),
    ('(module (memory 2) (func (export "_start")))', wasmtime.WasmtimeError),
])
def test_watchdog_is_joined_before_store_closes_and_runtime_can_retry(wasm_home: Path, monkeypatch: pytest.MonkeyPatch, source: str, exception) -> None:
    (wasm_home / 'python.wasm').write_text(source)
    runtime = WasmRuntime(wasm_home, memory_limit=65536)
    watchers, closed = [], []
    delete = wasmtime.Store._delete

    def thread(*args, **kwargs):
        watcher = Thread(*args, **kwargs)
        watchers.append(watcher)
        return watcher

    def delete_store(store, pointer):
        assert all(not watcher.is_alive() for watcher in watchers)
        closed.append(True)
        delete(store, pointer)

    monkeypatch.setattr(runtime_module, 'Thread', thread)
    monkeypatch.setattr(wasmtime.Store, '_delete', delete_store)
    for _ in range(2):
        if exception is None:
            runtime.run([], MemoryPath(), SimpleToken(), Event())
        else:
            with pytest.raises(exception):
                runtime.run([], MemoryPath(), SimpleToken(), Event())
        assert not watchers[-1].is_alive()
        assert runtime.lock.acquire(blocking=False)
        runtime.lock.release()
    assert len(watchers) == 2
    assert len(closed) == 2
