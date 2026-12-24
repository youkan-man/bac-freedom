# BacFreedom

**1つの IPv4 アドレス・UDP ポートで、複数の独立した BACnet デバイスを動かすための BAC0 パッチ／ローカル試験ツールです。**

共有する UDP エンドポイントの内側に BACnet ルーターと仮想ネットワークを作り、`ネットワーク番号 + 仮想 MAC アドレス` で通信先を区別します。各デバイスには独立した Device object、ポイント、要求応答の管理があります。同じ `analogValue:1` を複数のデバイスに置いても、個別に読み書きできます。

| デバイス | 共有する UDP 入口 | BACnet アドレス | Device instance |
|---|---|---|---|
| AHU-A | `127.0.0.1:47808` | `2000:1` | `1001` |
| AHU-B | `127.0.0.1:47808` | `2000:2` | `1002` |
| AHU-C | `127.0.0.1:47808` | `2001:1` | `1003` |

AHU-A と AHU-C は仮想 MAC が同じでも、ネットワーク番号で区別できます。`floor1/ahuA` のような任意のキーも付けられます。キーは Python 側の検索用で、BACnet パケットの宛先にはネットワーク番号と仮想 MAC を使います。

## インストール

Python 3.10 以上を使用します。プロジェクトの依存関係は、互換性を検証する BAC0 と BACpypes3 の組み合わせに固定しています。

```bash
git clone https://github.com/youkan-man/bac-freedom.git
cd bac-freedom
python -m venv .venv
```

Linux / macOS:

```bash
source .venv/bin/activate
python -m pip install -e .
```

Windows PowerShell:

```powershell
.venv\Scripts\Activate.ps1
python -m pip install -e .
```

## まず動かす

同梱設定には、上の表の3台と、それぞれの `Temperature` ポイントが入っています。

```bash
bac-freedom validate examples/lab.json
bac-freedom serve examples/lab.json
```

起動が完了すると、共有 UDP 入口・Device instance・BACnet アドレスを含む JSON を標準出力へ出します。`Ctrl+C` で全デバイスと UDP 接続を終了します。自動試験で実行時間を決める場合は、次のように指定します。

```bash
bac-freedom serve examples/lab.json --duration 5
```

別のターミナルから、BAC0 の通常の UDP クライアントで探索・読出しを行えます。

```bash
python examples/client.py
```

このクライアントは `127.0.0.1:47809` を使用します。共有入口 `127.0.0.1:47808` から経路を取得し、3台のデバイスごとにポイント名と値を表示します。クライアントも同じプロセス内の仮想ノードにすると、追加の UDP ポートを使わずに試験できます。

```bash
python examples/shared_devices.py
```

この例は2台に同じ `analogValue:1` を作成し、値を読み、AHU-A だけに書き込み、両方の値を再度読みます。

## ポイントを作成して値を読み書きする

デバイスとポイントを一度に作るには、ポイント名をキーにした辞書を `objects` に渡します。初期値は省略できます。同じ辞書から作ったデバイスも値とインスタンスを個別に持ちます。

```python
from bacfreedom import BacnetService

points = {
    "Room": {"type": "analog-input", "units": "degreesCelsius"},
    "Run": "binary-value",
    "Pulses": "accumulator",
}

with BacnetService() as service:
    a = service.create_device(name="AHU-A", objects=points)
    b = service.create_device(name="AHU-B", objects=points)
    before = a.get_values()
    a.set_values(Room=21.5, Run=True)
    a.add_pulses("Pulses", 3)
    print(a.get_values("Room", "Pulses"))  # {'Room': 21.5, 'Pulses': 3}
    assert b.get_values() == before
    a.set_values(before)
```

`get_values()` は全ポイントの実効値を登録順で返します。`set_values()` には名前付き引数や辞書を渡せます。優先度の高い指令が有効な間は、その指令が実効値に反映されます。[一括操作の実行例](examples/batch_points.py) では、変更通知を受け取りながら指令を解除し、`await a.wait_for_value("Setpoint", 22.0, timeout=2)` で反映を確認します。

```bash
python examples/batch_points.py
```

### ポイントのインスタンスを直接使う

各デバイスの `device.objects` で作成すると、そのデバイスへ即時に登録されます。戻り値は BAC0 または BACpypes3 の標準オブジェクトです。これを変数に保持しておくと、アドレスやポイント番号を組み立てずに、別の仮想デバイスからも読み書きできます。

```python
import asyncio

from bacfreedom import BacnetService


async def main():
    async with BacnetService() as service:
        device = service.create_device(name="AHU-A")
        client = service.create_device(name="Controller")
        points = device.objects
        room = points.analog_input("Room", 21.5, units="degreesCelsius")
        target = points.analog_value("Setpoint", 23.0, units="degreesCelsius")

        # センサー側でシミュレーション値を更新
        device.set_value(room, 22.0)
        assert device.get_value(room) == room.presentValue == 22.0
        assert points["Room"] is points["analog-input", 1] is room

        # 制御側は同じインスタンスを使い、BACnet 経由で読み書き
        assert await client.read_value(room) == 22.0
        await client.write_value(target, 24.0, priority=8)
        assert device.get_value(target) == 24.0
        await client.release_value(target, priority=8)
        assert await client.read_value(target) == 23.0


asyncio.run(main())
```

`instance` は種類ごとに各デバイスで 1 から自動採番します。番号を固定する場合は `points.analog_input("Outdoor", 12.0, instance=10)` のように指定します。名前や明示した番号が重複した場合はエラーになります。入力と積算計は既定で遠隔書き込みを拒否し、Python からは値を更新できます。

手元のデバイスでは `device.get_value("Room")` のように名前でも参照できます。別の仮想デバイスからは、同じ Lab 内で現在登録されているインスタンスを渡します。登録し直した場合は新しいインスタンスを使ってください。[値の読み書きと優先度](docs/configuration.md#値の読み書きと優先度) に詳しい動作をまとめています。

### 積算計の試験

`device.objects.accumulator()` は BACpypes3 標準の `AccumulatorObject` を返します。上の例の `device` と `client` を使い、10 パルスで 1 カウント、1 カウントで 0.01 kWh の電力量計を試せます。

```python
energy = device.objects.accumulator(
    "Energy",
    1200,
    units="kilowattHours",
    scale=0.01,
    prescale=(1, 10),
    max_pres_value=999999,
)
device.add_pulses(energy, 7)
device.add_pulses(energy, 18)
count = await client.read_value(energy)
assert count == 1202
print(f"{count * energy.scale.floatScale:.2f} kWh")  # 12.02 kWh
device.add_pulses(energy, 5)
assert device.get_value(energy) == 1203
```

積算値は符号なし整数です。換算係数、端数、上限の扱いは [積算計の設定](docs/configuration.md#積算計の設定) を参照してください。

### 複数のデバイスに同じ定義を使う

同じポイント定義を複数台に使う場合は、各デバイスの `objects.create_many(定義のリスト)` に渡します。[実行例](examples/object_factory.py) は [同じ JSON](examples/object_factory.json) を 2 台に適用して値を読み分けます。JSON 単体での起動も可能です。

```bash
python examples/object_factory.py
bac-freedom validate examples/object_factory.json
bac-freedom serve examples/object_factory.json --duration 5
```

全メソッドと標準クラスを直接指定する方法は [オブジェクトの登録](docs/configuration.md#オブジェクトの登録) を参照してください。

### ポイントを一括作成して値の変更を受け取る

`device.objects.many()` と `create_many()` は同じメソッドです。表から渡した余分な列や、その種類には使えないオプションを無視します。初期値の省略や不正な値には、種類に合う既定値を使います。型や名前の指定と、登録先での一意性は引き続き必要です。すべての項目を検証する場合は `strict=True` を指定してください。

```python
from bacfreedom import BacnetService


def changed(point, old, new):
    print(point.objectName, old, "→", new)


with BacnetService() as service:
    device = service.create_device(name="Meter")
    room, count = device.objects.many(
        [
            {"type": "analog-value", "name": "Room", "units": "degreesCelsius"},
            {"type": "accumulator", "name": "Pulses", "states": 3},
        ]
    )
    with device.watch(changed, room, count):
        device.set_value(room, 21.5)
        device.add_pulses(count, 17)
        input("外部クライアントから Room を変更できます。Enter で終了 ")
```

対象を省略した `with device.watch(changed):` は監視中に追加されたポイントも追跡します。`with` を抜けると例外時も登録を解除します。手動で解除する場合は `token = device.on_change([room, count], changed)` と `device.cancel_change(token)` を使えます。

外部クライアントからの書き込みも含め、実際の `presentValue` が変わったときに順番に通知します。登録直後や同じ値の再設定では呼び出しません。[コールバックの実行と解除](docs/configuration.md#値変更のコールバック) も参照してください。

## Python の依存性注入で使う

`BacnetService` をアプリケーションの組立て箇所で1つ作り、利用側のコンストラクタには `BacnetServiceProtocol` として渡せます。所有者が `with service` または `async with service` で起動すると、専用スレッドで BACnet 通信を処理します。複数の同期スレッドや別々の asyncio イベントループから、同じサービスと仮想デバイスを使えます。

```python
from bacfreedom import BacnetServiceProtocol


class EquipmentSetup:
    def __init__(self, bacnet: BacnetServiceProtocol) -> None:
        self._bacnet = bacnet

    def create(self):
        return self._bacnet.create_device(name="AHU-A", key="ahu/a")
```

デバイス作成は同期スレッドで `service.create_device(key="ahu/a")`、非同期コードで `await service.create_device_async(key="ahu/a")` を使えます。同期スレッドからも `device.set_value(point, value)` などを直接呼べます。通信結果を後で受け取る場合は `pending = service.submit(reader.read_value, point)` で依頼し、`pending.result(timeout=3)` で取得します。非同期コードでは `await reader.read_value(point)` を使えます。

`multiprocessing`／`multiprocess` では、親で起動したサービスを子プロセスへ渡します。子から `create_device()` を呼んでも、UDP 入口とデバイスの管理は親に集約されます。[プロセス間で共有する方法](docs/dependency-injection.md#別プロセスから同じサービスを利用する) を参照してください。

[依存性注入の例](examples/dependency_injection.py)、[4スレッドでの積算](examples/threaded_service.py)、[2プロセスでの積算](examples/process_service.py) を実行できます。

```bash
python examples/dependency_injection.py
python examples/threaded_service.py
python examples/process_service.py
```

アプリケーション単位のリソース管理、コンテナ向けのプロバイダー、モックへの差替えは [依存性注入のガイド](docs/dependency-injection.md) を参照してください。

## BAC0 の実行時パッチと共有モード

`install_patch()` を呼ぶと、`BAC0.start`、`BAC0.lite`、`BAC0.connect` に `shared=lab` を指定できます。共有モードは独立した BAC0 互換インスタンスを返します。`shared` のない起動は元の BAC0 に委譲します。パッチはその Python プロセス内で有効になり、インストール済みパッケージのファイルを書き換えません。`uninstall_patch()` で差替えを解除できます。

固定した BAC0／BACpypes3 の組み合わせで、次の互換修正も適用します。

- I-Am の同期／非同期 API の違いを吸収し、起動時の待機が終わらない問題を解消します。
- broadcast の受信口を持たない `/32`・一時 UDP ポートのクライアントでは、起動時の自発的な I-Am broadcast を省きます。宛先を指定した Who-Is への応答は継続します。
- BAC0 の書込み宛先解析を拡張し、通常の外部 BAC0 クライアントからも `2000:0x010203` のような複数バイトの仮想 MAC へ書き込めます。

```python
import asyncio

import BAC0
from bacfreedom import Lab, install_patch, uninstall_patch


async def main():
    install_patch()
    try:
        async with Lab(ip="127.0.0.1/8", port=47808, network=2000) as lab:
            async with BAC0.start(
                shared=lab,
                deviceId=1001,
                mac=1,
                localObjName="AHU-A",
                key="floor1/ahuA",
            ) as a:
                async with BAC0.start(
                    shared=lab,
                    deviceId=1002,
                    mac=2,
                    localObjName="AHU-B",
                    key="floor1/ahuB",
                ) as b:
                    a.add_analog_value("Temperature", 1, 21.5, units="degreesCelsius")
                    b.add_analog_value("Temperature", 1, 28.0, units="degreesCelsius")

                    client = lab.device(device_id=1099, mac=99, name="TestClient")
                    values = await asyncio.gather(
                        client.read(f"{a.address} analogValue 1 presentValue"),
                        client.read(f"{b.address} analogValue 1 presentValue"),
                    )
                    print(values)

                    await client._write(f"{a.address} analogValue 1 presentValue 23.0 - 8")
                    print(await client.read(f"{a.address} analogValue 1 presentValue"))
                    print(await client.read(f"{b.address} analogValue 1 presentValue"))
    finally:
        uninstall_patch()


asyncio.run(main())
```

`_write()` は BAC0 の完了待ちできる書込み API です。書込み結果を確認してから次の操作を行う試験では、`await` して使用します。上の指定は優先度8への書込みです。優先値を解除する場合は、同じ優先度へ `null` を書き込みます。

```python
await client._write(f"{a.address} analogValue 1 presentValue null - 8")
```

## パッチを使わず明示的に作成する

仮想デバイスの生成だけなら、BAC0 の起動関数を差し替える必要はありません。

```python
import asyncio
from bacfreedom import Lab


async def main():
    async with Lab(network=2000) as lab:
        a = lab.device(device_id=1001, mac=1, name="AHU-A", key="floor1/ahuA")
        b = lab.device(device_id=1002, mac=1, name="AHU-B", network=2001)

        a.add_analog_value("Temperature", 1, 21.5, units="degreesCelsius")
        b.add_binary_value("Running", 1, False)

        print(lab.get("floor1/ahuA").address)
        print(lab.get(1002).address)
        a["Temperature"].presentValue = 22.0

        await b.aclose()
        # AHU-A と共有 UDP 入口は引き続き動作します。
        print(a["Temperature"].presentValue)


asyncio.run(main())
```

`Lab` は同じプロセス・同じ asyncio イベントループで使用します。デバイス単体は `await device.aclose()` または `await lab.remove_device(device)`、全体は `await lab.aclose()` で終了できます。通常は `async with` を使うと、例外発生時にも終了処理が行われます。

仮想 MAC は1・3・6バイトに対応します。Python API で `mac` を省略すると、割り当てられた Device ID の `device_id + 1` を3バイトで表したアドレスを使います。例えば `device_id=1001` の自動 MAC は `0x0003ea` です。同じ ID からは同じ MAC が得られます。

## BAC0・BACpypes3 のオブジェクトを登録する

`device.add_object(obj)` にローカルオブジェクトを渡すと、登録したインスタンスをそのまま使えます。名前で取得しても、BACnet 経由で読み書きしても、同じオブジェクトが対象になります。

```python
import asyncio

from BAC0.core.devices.local.object import CharacterStringValueObject
from bacpypes3.local.multistate import MultiStateValueObject
from bacfreedom import Lab


async def main():
    async with Lab() as lab:
        device = lab.device(name="AHU-A")
        label = CharacterStringValueObject(
            objectIdentifier=("characterstringValue", 1),
            objectName="Label",
            presentValue="Normal",
            statusFlags=[0, 0, 0, 0],
        )
        mode = MultiStateValueObject(
            objectIdentifier=("multiStateValue", 1),
            objectName="Mode",
            numberOfStates=3,
            presentValue=1,
            statusFlags=[0, 0, 0, 0],
        )
        device.add_object(label)
        device.add_object(mode, writable=False)
        assert device["Mode"] is mode

        mode.presentValue = 2
        client = lab.device()
        value = await client.app.read_property(
            device.address, mode.objectIdentifier, "present-value"
        )
        print(value)  # 2


asyncio.run(main())
```

`add_analog_value()` と `add_binary_value()` も BACpypes3 標準のローカルオブジェクトを返します。`writable=False` のときは、登録先の Application が通信経由の書き込みを拒否します。型と書き込みの扱いは [オブジェクトの登録](docs/configuration.md#オブジェクトの登録) を参照してください。

## Device ID の自動割当て

`lab.device()` の `device_id`、共有モードの `BAC0.start()` の `deviceId` は省略できます。`None` を指定した場合も自動割当てになります。

```python
import asyncio
from bacfreedom import Lab


async def main():
    async with Lab() as lab:
        a = lab.device(name="AHU-A")
        b = lab.device(device_id=None, name="AHU-B")
        print(a.identity.device_id, b.identity.device_id)  # 1 2

        await a.aclose()
        c = lab.device(name="AHU-C")
        print(c.identity.device_id, b.identity.device_id)  # 1 2


asyncio.run(main())
```

自動割当ては `1〜4194302` の最小の空き番号を使い、同じ Lab の全ネットワークにあるデバイスとルーターの ID を避けます。ID と MAC を両方省略した場合は、その ID から作る MAC が同じネットワークで使用中なら次の候補へ進みます。明示した ID は保持し、`0` も明示指定できます。実際の番号は `device.identity.device_id` で取得できます。

割当ては新規デバイスの作成時に行います。動作中のデバイスを再採番せず、削除済みの ID は後から作るデバイスで再利用できます。割当て範囲は同じ Lab 内です。

JSON 設定も `device_id` の省略・`null` に対応します。設定全体の明示 ID を先に確保してから、配列順で自動割当てします。次の例では、後ろに書かれた固定 ID `1` を避け、先頭から `2`、`3`、`1` を割り当てます。`name` と `mac` は JSON では引き続き必要です。

```bash
bac-freedom validate examples/auto_ids.json
bac-freedom serve examples/auto_ids.json --duration 5
```

## 外部クライアントからのアクセス

### 共有 IP を指定して探索する

共有 IP に通常の Who-Is を送ると、ルーター（既定 ID `4194302`）と範囲内の仮想デバイスが個別に I-Am を返します。`device.objects` で登録したポイントは各仮想デバイスの `objectList` に入ります。クライアントで `2000:1` などの応答元を開いてください。ルーターの一覧にはルーター自身とネットワークポートが表示されます。

[BACnet Workbench Client 0.5.1](https://github.com/youkan-man/app-bacnet-client/releases/tag/v0.5.1) 以降では、次の手順で配下の機器を開けます。

1. 同じ PC で動かす場合は、BacFreedom を `127.0.0.1:47808`、クライアントの通信設定を `127.0.0.1:47809` にします。
2. 「保存した機器」で `127.0.0.1:47808` を登録し、「機器を探す」で「選択した機器のみ」を選んで探索します。
3. 探索結果で目的の Device ID の「オブジェクト」を開きます。`2000:0x000002@127.0.0.1` のように、仮想ネットワーク番号、MAC、共有入口を含む経路でポイントを読み取ります。

BACpypes3 の `who_is(address=IPv4Address(...))` は指定 IP と一致する1台だけを返します。外部の BAC0 または BACpypes3 クライアントでは、次のように `discover_devices` を使うと、共有 IP とポートから経路を自動取得して配下のデバイスを列挙できます。仮想ネットワーク番号の事前登録は不要です。

```python
from bacfreedom import discover_devices

app = client.this_application.app  # BACpypes3 の Application を使う場合は app = client
for iam in await discover_devices(client, "127.0.0.1:47808"):
    objects = await app.read_object_list(iam.pduSource, iam.iAmDeviceIdentifier)
    print(iam.iAmDeviceIdentifier, iam.pduSource, objects)
```

別プロセスで実行できる [examples/client.py](examples/client.py) は `--endpoint` で共有入口、`--ip` と `--port` でクライアント側のアドレスを指定できます。同じプロセスでは引き続き `await lab.register_routes(client)` または `await service.register_routes(client)` も使えます。

### クライアントに共有 IP を指定せず自動探索する

[BACnet Workbench Client 0.5.2](https://github.com/youkan-man/app-bacnet-client/releases/tag/v0.5.2) 以降で同じ PC の既定の BacFreedom を探すには、「機器を探す」→「通信設定」→「同じPCで試す」→「適用して探索」を選びます。接続先の事前登録は不要です。クライアントは `127.0.0.1/32:47809` で通信し、通常のブロードキャストに加え `127.0.0.1:47808` にも Who-Is を送ります。

サービス、`Lab`、CLI は既定でブロードキャスト受信が有効です。以下は Linux のループバックで `127.255.255.255:47808` 宛ての探索を受ける例です。受信を無効にする設定は `BacnetSettings(receive_broadcast=False)`、JSON では `lab.receive_broadcast` に `false` を指定します。

```python
from bacfreedom import BacnetService, BacnetSettings

settings = BacnetSettings()
with BacnetService(settings) as service:
    device = service.create_device(name="Meter")
    device.objects.accumulator("Pulses", 17)
    input("探索できたら Enter で終了します ")
```

上のサービスを起動したまま、同じ PC の別ターミナルで次のコマンドを実行します。共有 IP を指定せず、ルーターと `Meter`、その配下の `Pulses` を確認できます。

```bash
python examples/client.py --broadcast
```

クライアントの既定の送信元ポートは `47809` です。複数のクライアントを同時に起動する場合は `python examples/client.py --broadcast --port 0` で空きポートを選択できます。探索先のポートは変わりません。

- 別の PC から使う場合は、サービス側の `ip` を試験用 LAN の実際の IPv4 アドレスとプレフィックスに変更してください。ループバックは同じ PC 内だけで使えます。
- クライアントは同一サブネットのブロードキャスト宛てに、サービスの UDP ポートへ Who-Is を送ります。同じ PC でこのポートをクライアントも占有する場合は、クライアントの送信元ポートを分けるか、別の PC を使います。
- Workbench の新規設定ではブロードキャスト探索が有効です。保存済みの設定は引き継がれます。BacFreedom 側の UDP ポートを 47808 から変更した場合は、上記の共有 IP 指定でポートも指定できます。
- Linux で有効にすると1本のソケットで `0.0.0.0:ポート` を占有し、宛先を確認して設定 IP と対応するブロードキャストを受け取ります。`.255` 用の追加ソケットは作りません。OS ごとの動作は [設定と API](docs/configuration.md#lab) を参照してください。

## 識別と対応範囲

| 項目 | 扱い |
|---|---|
| IP・UDP ポート | ルーターが所有し、配下のデバイスで共有 |
| ネットワーク番号＋仮想 MAC | デバイス間で一意。パケットの振り分けに使用 |
| Device instance | ルーターを含めて一意。探索とデバイス情報キャッシュに使用 |
| ポイントの名前・オブジェクト番号 | 同じデバイス内で一意。別デバイスでは同じ値を使用可能 |
| 任意のキー | `lab.get()` の検索用。BACnet の独自拡張フィールドにはしない |
| 別プロセスの複数 BAC0 | それぞれが同じ UDP アドレスを直接 bind する構成は対象外 |
| 通信方式 | BACnet/IPv4 と標準の BACnet ネットワーク層ルーティング |

Device instance だけを変えても、通常の ReadProperty 要求に「宛先デバイスの instance」が含まれるわけではありません。そのため本ツールは、経路情報を持つ独立した BACnet アドレスを各デバイスに割り当てます。仮想 MAC は物理 NIC の MAC アドレスとは別物で、OS 側に IP エイリアスや VLAN を作る必要はありません。

`bacfreedom.ObjectFactory` はデバイスの Application を参照します。BAC0 の `ObjectFactory` の共有辞書にポイントを追加したり、辞書を初期化したりしません。既存の BAC0 の処理と併用できます。

本ツールはローカル試験向けです。BACnet/SC、IPv6、複数プロセス間の自動集約、BACnet 適合認証を提供するものではありません。BAC0 のすべての周辺機能を共有モードで保証するものでもありません。対応 API と設定の詳細は [docs/configuration.md](docs/configuration.md)、構成と終了処理は [docs/architecture.md](docs/architecture.md) を参照してください。

## 開発・検証

```bash
python -m pip install -e ".[test]"
pytest
```

テストでは、独立した BACpypes3 UDP クライアントから探索・読書きし、同じ UDP 送信元で異なる BACnet アドレスを識別できること、同じオブジェクト番号の値が混ざらないこと、デバイス停止後に他のデバイスが動作を続けることを確認します。具体的なテストと結果はリポジトリ内の `tests/` と CI を参照してください。

## 技術的な根拠

- [BAC0: Multiple BAC0 instances on one machine](https://bac0.readthedocs.io/en/stable/connect.html#multiple-bac0-instances-on-one-machine) — 通常の BAC0 はインスタンスごとに BACnet/IP ソケットを持ちます。
- [BACpypes3 公式 IP-to-VLAN サンプル](https://github.com/JoelBender/BACpypes3/blob/main/samples/ip-to-vlan.py) — 1つの IPv4 ルーターと仮想ネットワーク配下の複数 Application を構成します。
- [BACpypes3 issue #110](https://github.com/JoelBender/BACpypes3/issues/110) — 同一 IPv4 アドレス・ポートで独立したデバイスを公開する構成について、メンテナーがルーターと仮想 MAC の使用を説明しています。
