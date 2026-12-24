# Python の依存性注入で使う

`BacnetService` はアプリケーションから注入して使う Python オブジェクトです。`BacnetServiceProtocol` を受け取るクラスに対して、アプリケーションの組立て箇所から同じインスタンスを渡します。追加の DI ライブラリは必要ありません。

| 公開型 | 役割 |
|---|---|
| `BacnetSettings` | IP、ポート、ネットワーク番号などの変更不可な設定データ |
| `BacnetService` | Lab を所有し、起動・終了とデバイス管理を行う実装 |
| `BacnetServiceProtocol` | 利用側のクラスが依存する操作・属性のインターフェース |

`BacnetSettings(...)` と `BacnetService(...)` のコンストラクタはネットワーク接続を開始せず、実行中のイベントループも必要としません。同期アプリケーションは `with service`、非同期アプリケーションは `async with service` で起動・終了します。

## コンストラクタから受け取る

利用側のクラスは `BacnetServiceProtocol` を受け取り、自分でサービスを生成しません。

```python
from bacfreedom import BacnetServiceProtocol


class DeviceCatalog:
    def __init__(self, bacnet: BacnetServiceProtocol) -> None:
        self._bacnet = bacnet

    def device_id_for(self, key: str) -> int:
        return self._bacnet.get_device(key).identity.device_id
```

組立て箇所で実装を作り、必要なクラスへ渡します。次の例は、イベントループの作成前にサービスと利用側を構築し、アプリケーションの実行期間だけ起動します。

```python
import asyncio

from bacfreedom import BacnetService, BacnetSettings


async def run(service: BacnetService, catalog: DeviceCatalog) -> None:
    async with service:
        device = await service.create_device_async(name="AHU-A", key="ahu/a")
        device.objects.analog_value("Temperature", 21.5, units="degreesCelsius")
        print(catalog.device_id_for("ahu/a"))


settings = BacnetSettings(ip="127.0.0.1/8", port=47808, network=2000)
service = BacnetService(settings)
catalog = DeviceCatalog(service)
asyncio.run(run(service, catalog))
```

`DeviceCatalog` はサービスを借りて使います。共有サービスを終了するのは、作成した組立て箇所・DI コンテナの所有者です。利用側のクラスは `aclose()` を呼ばず、借りたサービスを個別の `async with` で囲みません。`BacnetServiceProtocol` は利用操作だけを公開し、起動・終了は具体実装の `BacnetService` に分けています。

## 2つの利用側で共有し、実際に通信する

[examples/dependency_injection.py](../examples/dependency_injection.py) は、そのまま実行できる例です。

```bash
python examples/dependency_injection.py
```

`EquipmentSetup` が2台の仮想デバイスを作成し、`TemperatureReader` が同じサービスから両方を検索して読み出します。後者も仮想クライアントを作るため、デバイス用の UDP ポートを追加する必要はありません。2台には同じ `analogValue:1` を置き、一方を別の仮想ネットワークにしています。

サービスはアプリケーション全体で共有し、[ObjectFactory](configuration.md#オブジェクトの登録) はデバイスごとの `device.objects` を使います。機器ごとにポイントを定義する関数には、その機器の `device.objects` だけを渡せます。

外部クライアントには、サービスの稼働中に各デバイスが独立した Device として応答します。ポイントの公開操作は不要です。共有 IP を指定する場合は `await discover_devices(client, service.endpoint)` で各デバイスの I-Am を取得できます。ブロードキャストの受信は既定で有効です。IP を指定せず自動探索する場合は [ブロードキャスト受信の設定](../README.md#クライアントに共有-ip-を指定せず自動探索する) を確認してください。

3台の Device ID と MAC は自動割当てです。読出しは各デバイスの BACnet アドレスを通る実際の要求応答で行います。結果と割当てられた ID を出力し、コンテキスト終了時に全デバイスが閉じたことも確認します。

## 複数のスレッドから呼び出す

サービスを起動すると、専用スレッドで1つの asyncio イベントループが動きます。Lab、UDP ソケット、仮想デバイス、BACnet の通信タスクはすべてこのループで管理します。起動したスレッドとは別のスレッドやイベントループから、同じサービスを利用できます。呼び出し元のイベントループが終了しても、サービスは稼働を続けます。

```python
from concurrent.futures import ThreadPoolExecutor
from bacfreedom import BacnetService

with BacnetService() as service:
    meter = service.create_device(key="meter")
    total = meter.objects.accumulator("Total")
    reader = service.create_device(key="reader")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(meter.add_pulses, [total] * 100))

    pending = service.submit(reader.read_value, total)
    assert meter.get_value(total) == 100
    assert pending.result(timeout=3) == 100
```

`create_device()`、`device.objects` による登録と検索、`get_value()`、`set_value()`、`add_pulses()` は内部で専用ループへ処理を渡し、結果を返します。デバイス ID やオブジェクト番号の採番と登録は、1回の呼び出しの中で完了します。非同期コードでは、これまで通り `await reader.read_value(total)` や `await service.discover()` を使えます。

非同期コードでのデバイス作成には `await service.create_device_async(key="meter")` を使います。呼び出し元のイベントループは作成中もほかの処理を進められます。同期の `service.create_device(key="meter", timeout=5.0)` は専用スレッドからの結果を既定で最大5秒待ちます。時間を超えると `TimeoutError` を返し、待機中の依頼を取り消します。すでに作成を始めていた場合は、専用スレッドで作成処理が戻ったときにそのデバイスを削除します。

### 呼び出し方を選ぶ

| 用途 | 呼び出し例 | 結果 |
|---|---|---|
| 同期スレッドから処理を依頼し、後で結果を受け取る | `pending = service.submit(reader.read_value, total)` | `concurrent.futures.Future`。取得は `pending.result(timeout=3)` |
| 同期スレッドで完了を待つ | `service.call(reader.read_value, total)` | 値または例外 |
| 呼び出し元のイベントループを止めずに待つ | `await service.invoke(meter.get_value, total)` | 値または例外 |

いずれも関数と引数を分けて渡します。非同期関数も専用ループ上で呼び出します。`result(timeout=...)` のタイムアウトは待機を打ち切ります。処理自体をキャンセルする場合は `pending.cancel()` を呼んでください。開始済みの書き込みは取り消せない場合があります。

- ポイントは同じ BAC0／BACpypes3 オブジェクトです。別スレッドで `point.presentValue` を直接変更すると、サービスの制御を通りません。`device.set_value(point, value)` を使ってください。ネイティブ API を直接扱う処理は関数にまとめて `service.call()` または `service.invoke()` に渡せます。
- 一括操作は `service.create_device(key="ahu", objects={"Room": "analog-input", "Run": "binary-value"})`、`device.set_values(Room=21.5, Run=True)`、`device.get_values()` の各呼び出しで専用ループへの依頼が1回です。非同期の利用側では `await service.create_device_async(...)`、`await service.invoke(device.set_values, Room=21.5, Run=True)`、`await service.invoke(device.get_values)` を使えます。
- 複数の同期操作を途中で他の呼び出しに割り込まれずに実行するには、短い同期関数にまとめて渡します。非同期処理は `await` の間に他の通信も進みます。専用スレッド内で同じサービスに同期関数を渡した場合は、その場で実行します。未完了の Future を専用スレッドが同期的に待って循環する場合は `RuntimeError` を返します。非同期関数には `await service.invoke(...)` を使ってください。
- `device.write()`、`device.i_am()`、`device.discover()`、`device.disconnect()` は、呼び出し元にイベントループがあればそこで await できる Future を、同期スレッドでは `concurrent.futures.Future` を返します。
- `device.cov(..., callback=...)` の通知は、登録時に実行中のイベントループがあればそのループで順番に届きます。登録したループを閉じる前に `device.cancel_cov(id)` を呼んでください。同期スレッドからの登録では専用ループがコールバックを実行するので、短時間で処理してください。
- `device.on_change(point, callback)` は登録元の asyncio ループに通知します。通常の同期スレッドから登録した同期関数は、通信ループとは別のスレッドで動きます。子プロセスから登録すると、そのプロセスにポイントの参照と変更前後の値が届きます。登録時のクロージャをそのまま使えます。終了前に `device.cancel_change(token)` で解除できます。
- 外部の BAC0／BACpypes3 クライアントを使う場合、`await service.register_routes(client)` はそのクライアントのイベントループから呼びます。

[examples/threaded_service.py](../examples/threaded_service.py) では4スレッドで積算し、同期・非同期の両方から同じ値を BACnet 経由で読み出します。

```bash
python examples/threaded_service.py
```

## 別プロセスから同じサービスを利用する

親プロセスで起動した `BacnetService` を子プロセスへ引数で渡します。標準ライブラリの `multiprocessing` と、外部パッケージの `multiprocess` に対応しています。以下は `spawn` を使用する例です。Python がマルチスレッド動作中の `fork` に警告を出すため、新規のコードでは `spawn` を推奨します。

```python
from multiprocessing import get_context

from bacfreedom import BacnetService, BacnetServiceProtocol


def simulate(service: BacnetServiceProtocol) -> None:
    sensor = service.create_device(key="sensor", network=2001)
    temperature = sensor.objects.analog_input("Room", 21.5)
    sensor.set_value(temperature, 23.0)


if __name__ == "__main__":
    ctx = get_context("spawn")
    with BacnetService() as service:
        reader = service.create_device(key="reader")
        child = ctx.Process(target=simulate, args=(service,))
        child.start()
        child.join()
        if child.exitcode:
            raise RuntimeError(f"child exited with code {child.exitcode}")
        point = service.get_device("sensor").objects["Room"]
        assert service.call(reader.read_value, point) == 23.0
```

- 起動した親が UDP ソケット、Lab、デバイス、ネイティブの BAC0／BACpypes3 オブジェクトを所有します。子からの操作はローカルの名前付きパイプで親の専用ループに渡します。プロセス間通信のために TCP／UDP ポートを追加する必要はありません。
- 子にはサービスを渡し、既存のデバイスやポイントは `service.get_device(key).objects[name]` で取得します。子が受け取るのは親の実体を指す参照です。親のオブジェクトや asyncio タスクを直接プロセス間で受け渡すことはできません。値の更新には `set_value()`、`set_values()`、`add_pulses()`、`write_value()` を使います。
- 子からも `with device.watch(callback):` と `await device.wait_for_value("Run", True, timeout=10)` を使えます。監視は1グループで1つの通信経路を使い、コールバックは登録した子で実行します。待機の判定は親で行います。子が待機をキャンセルした場合、親が通信の終了を検出して監視を解除するまで少し時間がかかります。
- 子の `await service.create_device_async(...)`、`await reader.read_value(point)`、`await service.discover()` も同じ親を利用します。COV コールバックは購読を登録した子プロセスで実行します。子を終了する前に `cancel_cov()` を呼んでください。
- 子での `close()` はその子の利用を終了します。親を停止すると共有も終了します。親が再起動した場合は、新しいサービス参照を子に渡してください。独立した試験環境が必要な場合は、別のポートを指定して各プロセス内でサービスを作成します。
- 同じアプリケーションの信頼できるプロセスだけで共有してください。プロセス間の引数と戻り値は Python の pickle を利用します。`call()`、`submit()`、`invoke()` には共有したデバイスのメソッドや、親からインポートできる関数を渡せます。

[examples/process_service.py](../examples/process_service.py) は子プロセス2つから同じ積算計を更新し、それぞれが作成した機器の値を親で確認します。

```bash
python examples/process_service.py
```

## アプリケーション全体のリソースとして登録する

同じエンドポイントを使う利用側には、アプリケーションの起動から終了まで1つのサービスを共有します。DI コンテナを使用する場合は、アプリケーション単位の singleton／resource として登録します。リクエストやメソッド呼出しのたびに新しいサービスを作ると、その都度同じ UDP ポートの所有を試みることになります。

サービス自体にプロセス全体のグローバル singleton はありません。どの範囲で共有するかは、組立て箇所または DI コンテナが決めます。

標準ライブラリの `asynccontextmanager` で、起動と終了を持つプロバイダーを作成できます。

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from bacfreedom import BacnetService, BacnetServiceProtocol, BacnetSettings


@asynccontextmanager
async def provide_bacnet(settings: BacnetSettings) -> AsyncIterator[BacnetServiceProtocol]:
    async with BacnetService(settings) as service:
        yield service


async def application() -> None:
    settings = BacnetSettings(ip="127.0.0.1/8", port=47808)
    async with provide_bacnet(settings) as bacnet:
        catalog = DeviceCatalog(bacnet)
        await bacnet.create_device_async(name="AHU-A", key="ahu/a")
        print(catalog.device_id_for("ahu/a"))
```

このプロバイダーはアプリケーション全体に対して1回だけ開き、そこで得た `bacnet` を各利用側へ渡します。利用側ごとに別々のプロバイダーを開く構成にはしません。

## モックへ差し替えてテストする

利用側が Protocol に依存していれば、サービスや Lab を起動せずにテストできます。標準ライブラリの `unittest.mock` を使い、同じ `DeviceCatalog` へテスト用の依存を渡します。

```python
from types import SimpleNamespace
from unittest.mock import create_autospec

from bacfreedom import BacnetServiceProtocol


fake = create_autospec(BacnetServiceProtocol, instance=True, spec_set=True)
fake.get_device.return_value = SimpleNamespace(identity=SimpleNamespace(device_id=123))

catalog = DeviceCatalog(fake)

assert catalog.device_id_for("ahu/a") == 123
fake.get_device.assert_called_once_with("ahu/a")
```

この例は実サービスを構築せず、ソケットも開きません。`spec_set=True` により、Protocol にないメソッド名や引数の誤りを見つけやすくします。非同期メソッドにも `create_autospec` が対応するため、`discover()` などを利用するクラスにも同じ方法で依存を差し替えられます。

## 公開操作とライフサイクル

| Protocol から使える操作・属性 | 内容 |
|---|---|
| `endpoint` | 共有する IPv4・UDP エンドポイント |
| `devices` | 現在管理している仮想デバイスの一覧 |
| `create_device(..., timeout=5.0)` | 同期でデバイスを作成。ID・MAC は省略可能 |
| `await create_device_async(...)` | 非同期でデバイスを作成。`Lab.device()` と同じ引数 |
| `get_device(key_or_device_id)` | キーまたは割当て済み ID で検索 |
| `await remove_device(device)` | 対象のデバイスだけを終了・削除 |
| `await register_routes(client)` | 外部 BAC0／BACpypes3 クライアントへ経路を登録 |
| `await discover(timeout=0.3)` | 仮想ネットワークで Who-Is 探索 |
| `submit(fn, ...)` / `call(fn, ...)` / `await invoke(fn, ...)` | 専用ループで関数を実行 |

ID の自動割当ては1つのサービスが所有する Lab 内で共有されます。複数の利用側から作成しても、既存デバイスとルーターの ID を避けます。個別の ID は `device.identity.device_id` から取得してください。

起動前・停止後でも `endpoint` と `devices`、具体実装の `is_running` は参照できます。`endpoint` は設定した共有 IP・ポート、稼働していないときの `devices` は空のタプル、`is_running` は `False` です。デバイス作成・検索・削除・探索などの操作には、サービスが稼働中であることが必要です。

所有者は同期なら `start_sync()` と `close()`、非同期なら `await start()` と `await aclose()` を使用できます。同時に起動しても専用スレッドと UDP 入口は1つです。起動を待つ全員がキャンセルした場合は取得済みのリソースを解放します。

停止を開始すると新たな呼び出しの受け付けを止め、未完了の処理をキャンセルし、デバイスと UDP ソケットを閉じて専用スレッドの終了を待ちます。停止の待機中に呼び出し元がキャンセルされても後片付けを完了します。再起動時は新しい空の Lab を作ります。以前のデバイスやポイントは再利用できません。

ライフサイクルの所有者は1か所に置きます。利用側ごとの入退場を参照数で管理する構成ではないため、同じサービスを独立した複数の `async with` で所有しません。サービスを借りるタスクの終了を待ってから、所有者が共有リソースを閉じます。

設定項目は `Lab` と同じです。[設定と API](configuration.md) の `lab` の項目を参照してください。設定を変えて独立した環境を作る場合は、別の `BacnetSettings` と `BacnetService` を生成します。
