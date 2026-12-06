"""Serialize physical radio operations on a dedicated owning thread.

The asyncio reactor handles network traffic while this worker switches or
transmits through the SDR. The application awaits each operation, so at most
one USB operation is outstanding. Opening and closing run on the same thread.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from ..radio import Transmission
from .ports import PreparedBurst, RadioPort


class RadioWorker:
    def __init__(self, factory: Callable[[], RadioPort]):
        self._factory = factory
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="radio")
        self._radio: RadioPort | None = None

    def _open(self):
        radio = self._factory()
        radio.__enter__()
        self._radio = radio
        return radio

    async def __aenter__(self):
        try:
            await self._call(self._open)
        except BaseException:
            # An in-flight open cannot be cancelled by cancelling its Future.
            # Queue cleanup behind it before releasing the owning thread.
            try:
                await self._call(self._close)
            finally:
                self._executor.shutdown(wait=True, cancel_futures=True)
            raise
        return self

    @property
    def radio(self) -> RadioPort:
        if self._radio is None:
            raise RuntimeError("Radio worker is not open")
        return self._radio

    def _close(self):
        if self._radio is not None:
            try:
                self._radio.__exit__(None, None, None)
            finally:
                self._radio = None

    async def __aexit__(self, *_):
        try:
            await self._call(self._close)
        finally:
            self._executor.shutdown(wait=True, cancel_futures=True)

    async def _call(self, operation, *args):
        future = self._executor.submit(operation, *args)
        return await asyncio.wrap_future(future)

    async def receive(self):
        return await self._call(self.radio.receive)

    async def transmit(self, burst: PreparedBurst, transmission: Transmission):
        return await self._call(self.radio.transmit, burst, transmission)
