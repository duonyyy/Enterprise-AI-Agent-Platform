"""Hold stdin to real owned containers so cancellation tests do not race CPU speed."""

import asyncio


def hold_docker_input(monkeypatch):
    started = asyncio.Queue()
    release = asyncio.Event()
    create = asyncio.create_subprocess_exec

    async def controlled_create(*args, **kwargs):
        process = await create(*args, **kwargs)
        if "start" in args and "--attach" in args and "--interactive" in args:
            assert process.stdin is not None
            write = process.stdin.write
            drain = process.stdin.drain
            pending = bytearray()

            def hold(data):
                pending.extend(data)

            async def flush():
                await release.wait()
                write(bytes(pending))
                pending.clear()
                await drain()

            process.stdin.write = hold
            process.stdin.drain = flush
            started.put_nowait(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", controlled_create)
    return started, release
