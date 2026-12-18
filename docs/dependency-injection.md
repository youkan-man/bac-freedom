# Python の依存性注入で使う

`BacnetService` はアプリケーションから注入して使う Python オブジェクトです。`BacnetServiceProtocol` を受け取るクラスに対して、アプリケーションの組立て箇所から同じインスタンスを渡します。追加の DI ライブラリは必要ありません。

| 公開型 | 役割 |
|---|---|
| `BacnetSettings` | IP、ポート、ネットワーク番号などの変更不可な設定データ |
| `BacnetService` | Lab を所有し、起動・終了とデバイス管理を行う実装 |
| `BacnetServiceProtocol` | 利用側のクラスが依存する操作・属性のインターフェース |

`BacnetSettings(...)` と `BacnetService(...)` のコンストラクタはネットワーク接続を開始せず、実行中のイベントループも必要としません。起動は `await service.start()` または `async with service` で行います。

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
        device = service.create_device(name="AHU-A", key="ahu/a")
        device.objects.analog_value("Temperature", 21.5, units="degreesCelsius")
        print(catalog.device_id_for("ahu/a"))


settings = BacnetSettings(ip="127.0.0.1/32", port=47808, network=2000)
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

3台の Device ID と MAC は自動割当てです。読出しは各デバイスの BACnet アドレスを通る実際の要求応答で行います。結果と割当てられた ID を出力し、コンテキスト終了時に全デバイスが閉じたことも確認します。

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
    settings = BacnetSettings(ip="127.0.0.1/32", port=47808)
    async with provide_bacnet(settings) as bacnet:
        catalog = DeviceCatalog(bacnet)
        bacnet.create_device(name="AHU-A", key="ahu/a")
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
| `create_device(...)` | `Lab.device()` と同じ引数でデバイスを作成。ID・MAC は省略可能 |
| `get_device(key_or_device_id)` | キーまたは割当て済み ID で検索 |
| `await remove_device(device)` | 対象のデバイスだけを終了・削除 |
| `await register_routes(client)` | 外部 BAC0／BACpypes3 クライアントへ経路を登録 |
| `await discover(timeout=0.3)` | 仮想ネットワークで Who-Is 探索 |

ID の自動割当ては1つのサービスが所有する Lab 内で共有されます。複数の利用側から作成しても、既存デバイスとルーターの ID を避けます。個別の ID は `device.identity.device_id` から取得してください。

起動前・停止後でも `endpoint` と `devices`、具体実装の `is_running` は参照できます。`endpoint` は設定した共有 IP・ポート、稼働していないときの `devices` は空のタプル、`is_running` は `False` です。デバイス作成・検索・削除・探索などの操作には、サービスが稼働中であることが必要です。

所有者は `BacnetService` の `start()`・`aclose()`、または非同期コンテキストマネージャーを使用します。稼働中の `start()` と停止済みの `aclose()` を繰り返しても、接続や終了処理を重複させません。同じ asyncio イベントループでの再起動では新しい空の Lab を作り、前回の `VirtualDevice` 参照は閉じたままです。デバイスは再起動後に作成してください。

最初の起動に使ったイベントループとの対応は、停止後も保持します。操作と再起動には同じループを使い、別のイベントループや同期ワーカースレッドから直接呼び出す使い方には対応しません。

ライフサイクルの所有者は1か所に置きます。利用側ごとの入退場を参照数で管理する構成ではないため、同じサービスを独立した複数の `async with` で所有しません。サービスを借りるタスクの終了を待ってから、所有者が共有リソースを閉じます。

設定項目は `Lab` と同じです。[設定と API](configuration.md) の `lab` の項目を参照してください。設定を変えて独立した環境を作る場合は、別の `BacnetSettings` と `BacnetService` を生成します。
