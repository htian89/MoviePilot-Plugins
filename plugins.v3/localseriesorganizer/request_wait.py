"""在等待服务响应头和正文期间都能取消任务，并限制一次请求的总耗时。"""
import asyncio


async def wait_for_response(response, cancelled, seconds, cancel_message):
    async with asyncio.timeout(seconds):
        task = asyncio.create_task(response)
        try:
            if cancelled is None:
                return await task
            while not task.done():
                if cancelled():
                    raise InterruptedError(cancel_message)
                await asyncio.wait((task,), timeout=0.25)
            if cancelled():
                raise InterruptedError(cancel_message)
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
