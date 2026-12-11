    async def create_test_clock(self, *, name, metadata=None, idempotency_key=None,
                                frozen_time=None):
        import time as _time

        return await self._call(
            self._stripe.test_helpers.TestClock.create_async(
                name=name,
                frozen_time=int(frozen_time or _time.time()),
                **self._opts(idempotency_key),
            ),
            mutation=True,
        )
