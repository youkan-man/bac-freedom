"""Two child processes, one BACnet endpoint owned by the parent."""

from multiprocessing import get_context

from bacfreedom import BacnetService, BacnetServiceProtocol


def simulate(bacnet: BacnetServiceProtocol, index: int) -> None:
    # Only the service is passed between processes. Resolve live points by key.
    meter = bacnet.get_device("meter")
    total = meter.objects["Total"]
    sensor = bacnet.create_device(key=f"sensor-{index}", network=2001)
    point = sensor.objects.analog_input("Room", 21.5 + index, units="degreesCelsius")
    assert bacnet.call(meter.read_value, point) == 21.5 + index
    meter.add_pulses(total, 50)


def main() -> None:
    ctx = get_context("spawn")
    with BacnetService() as service:
        meter = service.create_device(key="meter")
        total = meter.objects.accumulator("Total")
        children = [ctx.Process(target=simulate, args=(service, index)) for index in range(2)]
        for child in children:
            child.start()
        for child in children:
            child.join()
            if child.exitcode:
                raise RuntimeError(f"{child.name} exited with code {child.exitcode}")
        print(f"{service.endpoint}  Total = {meter.get_value(total)}")
        assert meter.get_value(total) == 100
        for index in range(2):
            sensor = service.get_device(f"sensor-{index}")
            print(sensor.address, sensor.get_value("Room"))


if __name__ == "__main__":
    main()
