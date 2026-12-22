"""Share a DI service with synchronous threads and an independent asyncio caller."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

from bacfreedom import BacnetService, BacnetServiceProtocol


def record_pulses(bacnet: BacnetServiceProtocol, count: int) -> None:
    meter = bacnet.get_device("meter")
    total = meter.objects["Total"]
    for _ in range(count):
        meter.add_pulses(total)


async def read_total(bacnet: BacnetServiceProtocol) -> int:
    point = bacnet.get_device("meter").objects["Total"]
    reader = bacnet.get_device("reader")
    return int(await reader.read_value(point))


def main() -> None:
    with BacnetService() as service:
        meter = service.create_device(key="meter")
        total = meter.objects.accumulator("Total")
        reader = service.create_device(key="reader", network=2001)

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(record_pulses, service, 25) for _ in range(4)]
            for job in jobs:
                job.result()

        # Pass the method and arguments separately. The service creates the
        # BACnet request on its own event loop.
        pending = service.submit(reader.read_value, total)
        local = meter.get_value(total)
        remote = pending.result(timeout=3)
        assert local == remote == asyncio.run(read_total(service)) == 100
        print(f"{service.endpoint}  {meter.address}  Total = {remote}")


if __name__ == "__main__":
    main()
