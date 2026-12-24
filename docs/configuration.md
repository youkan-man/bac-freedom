# 設定と API

## JSON 設定

`bac-freedom serve` と `bac-freedom validate` は同じ JSON 設定を使用します。ファイルは UTF-8 です。`validate` はソケットを開きません。未定義フィールド、重複した JSON キー、型の不一致、非有限数、重複したデバイス識別情報、オブジェクト番号・名前の重複を検証します。`serve` も全設定を検証してから起動します。

```json
{
  "lab": {
    "ip": "127.0.0.1/8",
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
| `ip` | `127.0.0.1/8` | 共有 UDP 入口の IPv4 アドレス。プレフィックス省略時は `/32` |
| `receive_broadcast` | `true` | IP ブロードキャストでの自動探索を受ける。プレフィックスとは独立して設定できる |
| `port` | `47808` | UDP ポート。1〜65535 |
| `network` | `2000` | デバイスの既定の仮想ネットワーク番号。1〜65534 |
| `ip_network` | `1` | ルーターの IPv4 側の BACnet ネットワーク番号。仮想側と異なる番号 |
| `router_device_id` | `4194302` | ルーターの Device instance。0〜4194302 |

`Lab` と `BacnetSettings` も既定でブロードキャストを受信します。無効にするには Python で `receive_broadcast=False`、JSON で `"receive_broadcast": false` を指定します。いずれの設定でも UDP ソケットは1本です。LAN では実際の IPv4 アドレスとプレフィックスを指定してください。

- Linux では `true` のとき、1本の UDP ソケットを `0.0.0.0` にバインドします。同一ホストの別 IP でもこのポートは使えません。`IP_PKTINFO` で宛先 IP を確認し、設定 IP とサブネットのブロードキャスト宛てを受理します。`255.255.255.255` 宛ては受信側のローカル IP が設定 IP に一致した場合に受理します。返信元は設定 IP とポートに固定します。
- Linux で `/32` を明示した場合やプレフィックスを省略した場合も、受信インターフェースのローカル IP が設定 IP と一致するサブネットブロードキャストを受理します。`false` の場合は指定 IP にだけバインドします。
- Windows など Linux 以外の OS では指定 IP にバインドし、ブロードキャストの配送は OS に依存します。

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

以下は CLI の JSON と Python の `device.objects.create_many(..., strict=True)` の要件です。Python の通常の一括作成では [省略時の既定値](#オブジェクトの登録) を使います。[設定例](../examples/object_factory.json) では、先頭の室温と後続の外気温を同じ種類にして、外気温だけに固定番号を指定しています。

| フィールド | 必須／既定値 | 意味 |
|---|---|---|
| `type` | 必須 | [対応するオブジェクト](#オブジェクトの登録) の JSON 名 |
| `name` | 必須 | ポイント名。同一デバイス内で重複不可 |
| `instance` | 自動 | 省略・`null` は自動採番。明示指定は 0〜4194302 の整数 |
| `value` | 必須 | アナログは BACnet Real の範囲の有限な数値、バイナリは真偽値、多状態は 1 から状態数までの整数、文字列は文字列、積算計は 0 から上限までの整数 |
| `units` | アナログと積算計、`noUnits` | BACnet EngineeringUnits の名前。例として `degreesCelsius`、`percent`、`kilowattHours` |
| `scale` | 積算計のみ、`1.0` | 1 カウントの倍率または BACnet Scale の選択肢 |
| `prescale` | 積算計のみ、省略時は等倍 | パルス数からカウントへの変換比 |
| `max_pres_value` | 積算計のみ、`4294967295` | カウント上限。標準名 `maxPresValue` でも指定可能 |
| `states` | 多状態のみ必須 | 状態名の配列または状態数（1〜65535）。配列の先頭が値 1 |
| `description` | ポイント名 | オブジェクトの説明文 |
| `writable` | 入力と積算計は `false`、他は `true` | `false` で通信経由の書き込みを拒否。ローカルの値は更新可能 |

同じデバイス内では種類と番号の組が一意です。自動採番では、登録済みの番号と定義全体の固定番号を確保し、定義順に種類ごとに 1 から最小の空き番号を選びます。別のデバイスでは同じ名前・番号を使えます。`NetworkPort-1` とデバイス自身の名前は予約済みです。`bac-freedom validate` で起動前に採番結果を確認できます。

## Python API

### Lab

```python
lab = Lab(
    ip="127.0.0.1/8",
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
| `lab.device(device_id=..., mac=..., name=..., network=..., key=..., objects=...)` | 仮想デバイスと初期ポイントを作成。`device_id` の省略・`None` は自動割当て |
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
| `device.objects` | このデバイスに登録するための `bacfreedom.ObjectFactory` |
| `device.add_analog_value(name, instance, value, units=..., writable=...)` | 独立したアナログポイントを追加 |
| `device.add_binary_value(name, instance, value, writable=...)` | 独立したバイナリポイントを追加 |
| `device.add_accumulator(name, instance, value, **properties)` | 積算計を追加。番号と初期値は省略可能 |
| `device.add_pulses(point, pulses=1)` | ローカルの積算計に模擬パルスを入力し、更新後の値を返す |
| `device.add_object(obj, *, writable=True)` | BAC0・BACpypes3 のローカルオブジェクトを登録し、同じインスタンスを返す |
| `device["Temperature"]` | 名前によるローカルオブジェクトの参照 |
| `await device.read("2000:2 analogValue 1 presentValue")` | BAC0 形式の読出し |
| `await device._write("2000:2 analogValue 1 presentValue 24 - 8")` | 完了待ちする BAC0 形式の書込み |
| `await device.aclose()` | このデバイスだけを終了 |

### 値の読み書きと優先度

`point = device.objects.analog_value("Target", 23.0)` の戻り値をそのまま使えます。`client` は同じ Lab に作った別の仮想デバイスです。

| 操作 | 動作 |
|---|---|
| `device.get_value(point)` | 所有デバイスで `point.presentValue` を直接取得 |
| `device.set_value(point, 22.0)` | 所有デバイスで標準のセッターを呼び出す。入力の模擬値も更新可能 |
| `device.get_values()` | 全ポイントの実効値を登録順にまとめた辞書。キーはポイント名 |
| `device.get_values("Room", point, ("binary-value", 1))` | 指定したポイントの実効値を取得。同じポイントは最初の1回だけ含む |
| `device.set_values(Room=21.5, Run=True)` | 複数ポイントを一括更新し、更新対象の実効値を辞書で返す |
| `device.set_values({point: 22.0, ("binary-value", 1): False})` | オブジェクト、名前、識別子をキーにして更新 |
| `await device.wait_for_value(point, 22.0, timeout=2)` | 実効値が指定値と一致するまで待ち、その値を返す。既に一致していればすぐに返す |
| `await client.read_value(point)` | 登録先へ ReadProperty を送り、現在の `presentValue` を取得 |
| `await client.write_value(point, 24.0, priority=8)` | 登録先へ WriteProperty を送る。優先度は省略可能 |
| `await client.release_value(point, priority=8)` | 指定した優先度の指令を BACnet の Null で解除。省略時は 16 |

取得した値は `Real`、`BinaryPV`、`CharacterString` などの標準型です。ローカルの `get_value` と `set_value` には名前、`("analogValue", 1)`、`point.objectIdentifier` も渡せます。既存の `point.presentValue` や BAC0 の文字列 API も使えます。

通信するメソッドは、インスタンスの所属先と現在の登録を確認して宛先を決めます。同名・同番号のポイントが別の機器にあっても区別できます。別の Lab、登録解除済みのポイント、終了したデバイスの古い参照は使用できません。自分自身のポイントには `get_value` と `set_value` を使います。

優先度制御に対応するポイントでは、1 が最優先で 16 が最低です。標準の出力では `set_value` と優先度を省略した `write_value` は優先度 16 で動作します。優先度 8 の指令中に `set_value(point, 22.0)` を呼んでも、8 の指令が優先されます。8 を解除すると次の有効な指令が反映され、全て解除すると `relinquishDefault` に戻ります。読み取り専用のポイントへの遠隔書き込みは `writeAccessDenied` になります。

### 一括操作と待機

`get_values` と `set_values` はデバイス内の操作です。サービスの専用ループで各呼び出しを一度に処理します。`points.many(...)` の戻り値をそのまま `device.get_values(作成したタプル)` に渡せます。引数の省略で全件、空リストの指定で0件です。

`set_values` は、全件の参照先、重複、型変換、積算計の上限と多状態の範囲を確認してから、指定順に `set_value` を呼びます。独自のセッターが更新途中に例外を出した場合、反映済みの値は残ります。`before = device.get_values()` で保存した値を `device.set_values(before)` で再設定できます。保存対象は実効値だけです。優先度配列や積算計の換算途中の端数は復元しません。

`wait_for_value` は指定値をポイントの標準型に変換して一致を判定します。既定の待ち時間は5秒です。正の有限秒を指定でき、期限を過ぎると `asyncio.TimeoutError`、ポイントやデバイスが削除されると `ApplicationNotStarted` になります。完了、タイムアウト、キャンセル時に待機用の監視を解除します。同期コードからは `service.call(device.wait_for_value, "Run", True, timeout=2)` を使えます。

### 値変更のコールバック

`token = device.on_change(point, callback)` で登録し、`device.cancel_change(token)` で解除します。`device.objects.on_change` と `device.objects.cancel_change` も同じ登録先を使います。ポイントは登録済みのオブジェクト、名前、または `("analog-value", 1)` で指定できます。

- 複数ポイントには `device.on_change([room, "Run"], callback)`、全ポイントには `device.on_change(None, callback)` を使います。全ポイントを選んだ場合は追加されたポイントも監視します。対象を指定した場合はそのインスタンスだけを監視し、重複はまとめます。
- `with device.watch(callback, room, "Run"):` はブロック終了時に登録を解除します。`with device.watch(callback):` で全ポイントを監視できます。解除までに受け付けた通知は引き続き非同期で処理します。手動で解除するときも `device.cancel_change(token, drain=True)` で同じ動作になります。既定の手動解除では保留中の通知を打ち切ります。
- `callback(point, old, new)` に対象のオブジェクト、変更前の値、変更後の値を渡します。同期関数と `async def` の両方に対応します。各登録の通知は非同期に順番に届き、登録時の初期値は通知しません。
- ローカル操作、BACnet の WriteProperty・WritePropertyMultiple、指令解除で実際の値が変わると通知します。拒否された要求や優先度の低い指令で値が変わらなければ通知しません。失敗したコールバックはログに残し、次の変更を引き続き受け取ります。
- BACpypes3 の標準監視機能を使います。これを持たない `AccumulatorObject` などでは `set_value`、`add_pulses`、BACnet 書き込みの完了時に値を比較します。生の `presentValue` への直接代入だけは登録中に50ミリ秒間隔で確認するため、短時間の中間値を取りこぼすことがあります。連続更新には `device.set_value` または `device.add_pulses` を使ってください。
- ポイントを削除するとそのインスタンスを監視対象から外し、デバイス終了時に全登録を解除します。処理中の通知を待ちたい場合は終了前にコールバックからイベントなどで完了を知らせてください。[実行例](../examples/batch_points.py) は `asyncio.Queue` で通知を受け取ります。BACnet の COV 購読は別途 `device.cov` で行います。

### オブジェクトの登録

`points = device.objects` として使います。`Lab.device()`、`BacnetService.create_device()`、`BAC0.start(shared=lab)` で作ったデバイスで共通です。各メソッドは登録済みの標準オブジェクトを返します。

| Python の呼び出し例 | JSON の `type` | 標準クラス（既定） |
|---|---|---|
| `points.analog_input("Room", 21.5, units="degreesCelsius")` | `analog-input` | `AnalogInputObject` |
| `points.analog_output("Valve", 50, units="percent")` | `analog-output` | `AnalogOutputObject` |
| `points.analog_value("Target", 23.0)` | `analog-value` | `AnalogValueObjectCmd` |
| `points.binary_input("Alarm", False)` | `binary-input` | `BinaryInputObject` |
| `points.binary_output("Start", False)` | `binary-output` | `BinaryOutputObject` |
| `points.binary_value("Enabled", True)` | `binary-value` | `BinaryValueObjectCmd` |
| `points.multistate_input("Speed", 1, states=3)` | `multi-state-input` | `MultiStateInputObject` |
| `points.multistate_output("Select", 2, states=["Off", "On"])` | `multi-state-output` | `MultiStateOutputObject` |
| `points.multistate_value("Mode", 1, states=["Off", "Cool", "Heat"])` | `multi-state-value` | `MultiStateValueObject` |
| `points.character_string("Label", "設備A")` | `characterstring-value` | BAC0 の `CharacterStringValueObject` |
| `points.accumulator("Energy", 1200, units="kilowattHours")` | `accumulator` | BACpypes3 の `AccumulatorObject` |

第 2 引数は初期値です。省略するとアナログは `0.0`、バイナリは `False`、多状態は `1`、文字列は空文字、積算計は `0` になります。固定番号は `instance=10`、書き込み可否は `writable=False` のように指定します。Python の個別作成では `covIncrement=0.25` などの標準プロパティもキーワードで指定できます。

`points["Room"]`、`points["analog-input", 1]`、`points["analogInput", 1]` で登録したインスタンスを参照できます。番号・名前は Application の現在の登録内容を使います。`for obj in points` では Device と Network Port も含めて列挙します。

`device.objects.points()` は Device と Network Port を除き、`presentValue` のある標準オブジェクトをタプルで返します。`points.create_many(definitions)` と `points.many(definitions)` はその呼び出しで登録した標準オブジェクトを入力順のタプルで返します。

Python の `objects=` と `many()` は、従来の定義行のリストに加えて、名前をキーにした辞書を受け取ります。値には型名またはオプションの辞書を指定します。共通の辞書やリストは変更しないため複数台に再利用できます。JSON ファイルの `objects` は引き続き配列で指定します。

```python
from bacfreedom import PointDefinitions

common: PointDefinitions = {
    "Run": "binary-value",
    "Meter": {"type": "accumulator", "max_pres_value": 9999},
}
a = lab.device(name="A", objects=common)
b = lab.device(name="B", objects=common)
extra = a.objects.many({"Alarm": "binary-input", "Label": "characterstring-value"})
print(a.get_values(extra))
```

`Lab.device`、`service.create_device`、`await service.create_device_async`、パッチ適用中の `BAC0.start(shared=lab, ...)` で同じ `objects=` と `strict=` を指定できます。初期ポイントはデバイスを公開する前に登録します。型ヒントには `bacfreedom` の `PointKind`（型名）、`PointDefinitions`（一括定義）、`PointSelection`（監視・取得対象）を使えます。

- 既定では未知の列、種類に合わない項目、無効なオプションを無視します。`value` が省略・`None`・不正な値なら個別作成時と同じ初期値になります。多状態の `states` がない場合は2状態とし、指定された初期値が3〜65535ならその番号まで状態を用意します。
- 定義行には `type` と `name` が必要です。名前をキーにした辞書ではキーが `name` になります。キーと異なる名前、重複、不正な `instance` はエラーです。登録に失敗した場合は、その呼び出しで追加した分だけを取り消します。
- `strict=True` は CLI と同じ [objects](#objects) の検証を行います。初期値の誤りや未知の項目を検出したい場合に使います。

その他の標準クラスも、`create()` にクラスとコンストラクタ引数を渡して登録できます。作成済みのインスタンスには `add()` を使います。

```python
from BAC0.core.devices.local.object import DateValueObject
from bacpypes3.primitivedata import Date

today = points.create(DateValueObject, "Today", presentValue=Date.now(), writable=False)
other = DateValueObject(
    objectIdentifier=("dateValue", 10), objectName="Other", presentValue=Date.now()
)
assert points.add(other) is other
```

`device.add_object(obj)` はオブジェクトのクラス、プロパティ、`write_property()` を差し替えません。既定の書き込み動作は渡したオブジェクトに従います。`device.add_object(obj, writable=False)` とすると、このデバイスに登録している間だけ BACnet 経由の書き込みを拒否します。Python からの直接操作には元のクラスの動作が適用されます。

アナログ値とバイナリ値は、書き込み可否によって使用する標準型が変わります。出力は BACpypes3 の標準の優先度制御を使います。`writable=True` は他の種類に優先度制御を追加する指定ではありません。

| 対象 | `writable=True` | `writable=False` |
|---|---|---|
| `add_analog_value()` / `analog-value` | `bacpypes3.local.analog.AnalogValueObjectCmd` | `bacpypes3.local.analog.AnalogValueObject` |
| `add_binary_value()` / `binary-value` | `bacpypes3.local.binary.BinaryValueObjectCmd` | `bacpypes3.local.binary.BinaryValueObject` |

ルーターと各デバイスには `bacpypes3.local.device.DeviceObject` と `bacpypes3.local.networkport.NetworkPortObject` を使用します。これらの識別情報や経路を変更する要求と、読取専用ポイントへの書き込みは Application が `writeAccessDenied` で拒否します。`WritePropertyMultiple` に禁止対象が含まれる場合は、値を変更する前に最初の禁止対象を `firstFailedWriteAttempt` で返します。許可した要求の型変換、優先度制御、値の更新は BACpypes3 が処理します。

### 積算計の設定

`points.accumulator()` が返す `bacpypes3.object.AccumulatorObject` はそのまま `get_value`、`set_value`、`read_value`、`write_value` に渡せます。[設定例](../examples/object_factory.json) と同じ電力量計を標準型で作る例です。

```python
from bacpypes3.basetypes import Prescale, Scale

energy = device.objects.accumulator(
    "Energy",
    1200,
    units="kilowattHours",
    scale=Scale(floatScale=0.01),
    prescale=Prescale(multiplier=1, moduloDivide=10),
    maxPresValue=999999,
)
device.add_pulses(energy, 25)
assert await client.read_value(energy) == 1202
device.add_pulses(energy, 5)
assert device.get_value(energy) == 1203
```

- `prescale=(1, 10)` は 10 パルスにつき 1 カウントです。JSON では `[1, 10]` または `{"multiplier": 1, "moduloDivide": 10}` を指定します。両方とも正の 32 ビット整数です。端数は機器とポイントごとに次回へ繰り越します。パルスの加算で上限を超えると 0 に戻り、残りを加算します。`outOfService=True` の間は模擬パルスを無視します。
- `presentValue` は換算前の `Unsigned` です。`scale=0.01` と `{"floatScale": 0.01}` は読出し値に 0.01 を掛けます。`{"integerScale": -2}` または `Scale(integerScale=-2)` は 10 の -2 乗を掛けます。換算は読み手が行います。
- `max_pres_value` は 0〜4294967295 で指定します。初期値と `set_value` での直接指定は 0〜上限の整数に限ります。`writable=True` で BACnet 経由の積算値設定を許可できます。範囲外は `valueOutOfRange` になります。積算値を設定し直すとパルスの端数もリセットされます。
- `add_pulses` で入力した分だけ積算します。自動のパルス発生、パルスレートの算出は行いません。使用中の BACpypes3 版では積算計に COV 通知の実装がないため、現在値は `read_value` で読み出してください。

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
