# 設定と API

## JSON 設定

`bac-freedom serve` と `bac-freedom validate` は同じ JSON 設定を使用します。ファイルは UTF-8 です。`validate` はソケットを開きません。未定義フィールド、重複した JSON キー、型の不一致、非有限数、重複したデバイス識別情報、オブジェクト番号・名前の重複を検証します。`serve` も全設定を検証してから起動します。

```json
{
  "lab": {
    "ip": "127.0.0.1/32",
    "port": 47808,
    "network": 2000,
    "ip_network": 1,
    "router_device_id": 4194302
  },
  "devices": [
    {
      "device_id": 1001,
      "mac": 1,
      "name": "AHU-A",
      "key": "floor1/ahuA",
      "objects": [
        {
          "type": "analog-value",
          "name": "Temperature",
          "instance": 1,
          "value": 21.5,
          "units": "degreesCelsius",
          "writable": true
        },
        {
          "type": "binary-value",
          "name": "Running",
          "instance": 1,
          "value": false,
          "writable": true
        }
      ]
    }
  ]
}
```

### lab

`lab` 自体を省略すると、すべて既定値になります。

| フィールド | 既定値 | 意味 |
|---|---|---|
| `ip` | `127.0.0.1/32` | 共有 UDP 入口の IPv4 アドレス。プレフィックス省略時は `/32` |
| `port` | `47808` | UDP ポート。1〜65535 |
| `network` | `2000` | デバイスの既定の仮想ネットワーク番号。1〜65534 |
| `ip_network` | `1` | ルーターの IPv4 側の BACnet ネットワーク番号。仮想側と異なる番号 |
| `router_device_id` | `4194302` | ルーターの Device instance。0〜4194302 |

### devices

`devices` は1件以上必要です。複数ネットワークを使用する場合、デバイスごとの `network` で指定します。

| フィールド | 必須 | 意味 |
|---|---|---|
| `device_id` | いいえ | 省略・`null` で自動割当て。明示する場合は0〜4194302の整数。ルーターを含めて重複不可 |
| `mac` | はい | 仮想 MAC。整数、`"0x010203"`、`"01:02:03"` など。1・3・6バイト。全ゼロはルーター用に予約 |
| `name` | はい | Device object の名前。空文字不可 |
| `key` | いいえ | ローカルの検索用キー。指定する場合は空文字・重複不可 |
| `network` | いいえ | 仮想ネットワーク番号。省略時は `lab.network` |
| `objects` | いいえ | ポイント定義の配列。省略時は空配列 |

`device_id` の自動割当てでは、ルーターの ID と設定内のすべての明示 ID を先に確保します。その後、配列順で `1〜4194302` の最小の空き番号を割り当てます。後ろの要素や別ネットワークにある明示 ID も避けます。`0` は明示指定で使用できます。真偽値・数値文字列・小数は ID として扱いません。

`bac-freedom validate` の出力では、自動割当て後の整数 ID を確認できます。同じ入力からは同じ結果が得られ、解決済み設定を再検証しても番号は変わりません。実行例は [examples/auto_ids.json](../examples/auto_ids.json) にあります。`name` と `mac` の指定は必要です。

MAC はバイト列として識別します。整数 `1` と `"0x01"` は同じです。`"0x000001"` は3バイトなので、1バイトの `"0x01"` とは異なります。同じ MAC を別ネットワークで使用できます。BACpypes3 クライアントによる NetworkPort の `macAddress` 読出しに対応するため、2・4・5バイトの指定は拒否します。

整数は値を表せる最小の対応長に変換します。1〜255は1バイト、256〜16777215は3バイト、16777216〜281474976710655は6バイトです。16進文字列と Python の `bytes` は、先頭のゼロを含む指定長を保ちます。

### objects

CLI では `analog-value` と `binary-value` を扱います。その他のローカルオブジェクトは Python API の `add_object()` で追加してください。

| フィールド | 必須／既定値 | 意味 |
|---|---|---|
| `type` | 必須 | `analog-value` または `binary-value` |
| `name` | 必須 | ポイント名。同一デバイス内で重複不可 |
| `instance` | 必須 | 0〜4194302。同一デバイス内で同じ type と instance の組を重複させない |
| `value` | 必須 | analog は有限な数値、binary は JSON の `true` / `false` |
| `units` | analog のみ、`noUnits` | BACnet EngineeringUnits。例: `degreesCelsius`、`percent` |
| `writable` | `true` | BACnet 経由の書込みを許可するか |

`writable=true` は優先度付きのコマンド可能な値です。`writable=false` ではネットワーク経由の書込みを拒否します。Python からのローカル値更新は可能です。`NetworkPort-1` とデバイス自身の名前は予約済みです。analog 値は BACnet Real の範囲内で指定してください。

## Python API

### Lab

```python
lab = Lab(
    ip="127.0.0.1/32",
    port=47808,
    network=2000,
    ip_network=1,
    router_device_id=4194302,
)
```

| 操作 | 意味 |
|---|---|
| `async with Lab(...) as lab` | 起動と終了をまとめて管理 |
| `await lab.start()` | 明示的な起動 |
| `await lab.aclose()` | 子デバイス・仮想ネットワーク・UDP 入口の終了 |
| `lab.device(device_id=..., mac=..., name=..., network=..., key=...)` | 仮想デバイスを作成。`device_id` の省略・`None` は自動割当て |
| `lab.get(key_or_device_id)` | キーまたは Device instance から検索 |
| `lab.devices` | 現在のデバイス一覧 |
| `await lab.remove_device(device)` | 指定したデバイスだけを終了 |
| `await lab.register_routes(client)` | 外部 BAC0／BACpypes3 クライアントへ既存仮想ネットワークへの経路を登録 |

新しい仮想ネットワークを追加した後は、必要に応じて `register_routes` を再実行してください。各 Lab の network 番号は、同じ BACnet 通信網内で衝突しない番号を使用します。

Python API の `device_id` を省略するか `None` にすると、同じ Lab 内の全デバイスとルーターを除いて、`1〜4194302` の最小の空き番号を割り当てます。例えば `lab.device(name="AHU-A")` で作成でき、決定した番号は `device.identity.device_id` から取得できます。

Python API では `mac` も省略できます。その場合は、決定した ID から `(device_id + 1).to_bytes(3, "big")` を作ります。例えば `device_id=1001` の MAC は `0x0003ea` です。ID と MAC がともに自動の場合、この MAC が同じネットワークで使用中なら、その ID 候補も飛ばします。明示した ID は変更せず、対応する MAC が使用中なら重複エラーにします。JSON 設定の `mac` は明示的に指定してください。

自動割当ては新規作成時に限ります。既存デバイスの ID は変更せず、削除した ID は後続の新規作成で再利用できます。管理範囲は同じ Lab 内で、外部機器や別 Lab の ID を探索して調整する処理は行いません。

### 仮想デバイス

| 操作／属性 | 意味 |
|---|---|
| `device.identity` | 共有 endpoint、network、mac、device_id、key を持つ識別情報 |
| `device.identity.device_id` | 自動割当てまたは明示指定で決定した Device instance |
| `device.address` | `2000:1` 形式の BACnet アドレス |
| `device.app` | このデバイスの BACpypes3 Application |
| `device.this_application.app` | BAC0 の既存コード向けの参照 |
| `device.add_analog_value(name, instance, value, units=..., writable=...)` | 独立したアナログポイントを追加 |
| `device.add_binary_value(name, instance, value, writable=...)` | 独立したバイナリポイントを追加 |
| `device.add_object(obj, *, writable=True)` | BAC0・BACpypes3 のローカルオブジェクトを登録し、同じインスタンスを返す |
| `device["Temperature"]` | 名前によるローカルオブジェクトの参照 |
| `await device.read("2000:2 analogValue 1 presentValue")` | BAC0 形式の読出し |
| `await device._write("2000:2 analogValue 1 presentValue 24 - 8")` | 完了待ちする BAC0 形式の書込み |
| `await device.aclose()` | このデバイスだけを終了 |

### オブジェクトの登録

`device.add_object(obj)` はオブジェクトのクラス、プロパティ、`write_property()` を差し替えません。既定の書き込み動作は渡したオブジェクトに従います。`device.add_object(obj, writable=False)` とすると、このデバイスに登録している間だけ BACnet 経由の書き込みを拒否します。Python からの直接操作には元のクラスの動作が適用されます。

ポイント作成用のメソッドと JSON 設定は、次の BACpypes3 標準型を使います。

| 対象 | `writable=True` | `writable=False` |
|---|---|---|
| `add_analog_value()` / `analog-value` | `bacpypes3.local.analog.AnalogValueObjectCmd` | `bacpypes3.local.analog.AnalogValueObject` |
| `add_binary_value()` / `binary-value` | `bacpypes3.local.binary.BinaryValueObjectCmd` | `bacpypes3.local.binary.BinaryValueObject` |

ルーターと各デバイスには `bacpypes3.local.device.DeviceObject` と `bacpypes3.local.networkport.NetworkPortObject` を使用します。これらの識別情報や経路を変更する要求と、読取専用ポイントへの書き込みは Application が `writeAccessDenied` で拒否します。`WritePropertyMultiple` に禁止対象が含まれる場合は、値を変更する前に最初の禁止対象を `firstFailedWriteAttempt` で返します。許可した要求の型変換、優先度制御、値の更新は BACpypes3 が処理します。

### BAC0 起動関数へのパッチ

```python
install_patch()
device = BAC0.start(
    shared=lab,
    deviceId=1001,
    mac=1,
    localObjName="AHU-A",
    network=2000,
    key="floor1/ahuA",
)
```

`BAC0.lite`、`BAC0.connect` も同じ共有モードを受け付けます。`Lab` が IPv4 接続を所有するため、各仮想デバイスのために別 IP や UDP ポートを用意する必要はありません。

共有モードでは `deviceId` または `device_id` を省略できます。`None` も自動割当てです。例えば `BAC0.start(shared=lab, localObjName="AHU-A")` で ID と MAC を自動設定して作成できます。

このパッチは明示的に有効化する実行時パッチです。`import bacfreedom` だけでは BAC0 を変更しません。`install_patch()` は起動関数に加えて、次の2つの処理を差し替えます。

| 対象 | 適用内容 |
|---|---|
| `Lite._i_am` | I-Am の同期／非同期 API に対応。broadcast を持たない `/32`・一時 UDP ポートでは起動時の自発的な broadcast を省略し、宛先指定の Who-Is 応答を維持 |
| `WriteProperty.build_wp_request` | BACnet アドレスを独立して解析し、通常の外部 BAC0 クライアントから複数バイトの16進 MAC への書込みに対応 |

`uninstall_patch()` は本ツールが差し替えた起動関数と上記の互換修正を元へ戻します。パッチを解除する前に、作成したデバイスと Lab を終了してください。

通常の BAC0 接続で必要な ping、トレンド保存、DB連携等の周辺機能すべてを、仮想デバイスに対して自動で有効化するものではありません。共有モードでは通信とデバイス分離、ポイント作成、試験の起動・終了を中心に扱います。
