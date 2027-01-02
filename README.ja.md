# judge

[English](README.md)

judge は、回答の形式を指定して AI モデルに質問し、リクエストと回答を非公開のディレクトリに保存します。後から Python やシェルスクリプトを使って、どの入力に対する回答かを確認し、自分で決めた合否のルールを当てはめられます。モデルに再度問い合わせる必要はありません。

## 用途

判断のもとになった資料と回答を一緒に残したいときに使います。例えば、サポート窓口で、問い合わせを担当するチーム、影響の大きさ、緊急性が高い確率を尋ねられます。

- **choice** は名前付きの選択肢から一つを選びます。
- **score** は 0 から始まる順序付きの尺度で評価します。
- **noul** はある記述が真である確率を 0 から 1 の範囲で見積もります。

回答をすぐに得るには `ask`、検証用の受領証が必要な場合は `assess` を使います。複数の質問をセットにすると、指定したすべての対象について回答がそろったかを確認できます。

保存した評価から合否を決めるには [`gate`](docs/usage.md#apply-a-policy-to-a-verified-answer) を使います。受領証を検証してから、自分で書いたルールとしきい値を当てはめ、`pass`、`fail`、`undetermined` を返します。終了コードも結果ごとに異なります。モデルが報告する確信度は校正されておらず、`pass` だけで行動が許可されることはありません。

## 保護の仕組みと限界

- judge は送信前に呼び出しの予約を記録します。失敗した試行も回数に含まれることがあります。新しいセッションでは 24 時間以内に最大 500 回呼び出せます。
- 検証に成功すると、保存された回答とモデルへの入力、作業 ID、目的、改訂番号の対応を確認できます。受領証は別に保管し、セッションのファイルも残してください。
- 検証にはローカルのファイルと署名のないハッシュ値を使います。記録と受領証の両方を書き換えられる人は一致を偽装できます。誰が回答したか、回答が正しいか、資料に漏れがないかは確認できません。
- 回答は参考情報です。行動は利用者が決めます。バックエンドに渡してよい情報だけを送ってください。呼び出しには料金がかかる場合があります。
- ワーカーの停止を確認できない場合、セットの再実行はできません。中断前に送信したリクエストには料金がかかることがあります。

## 動作環境

CLI には Linux で Python 3.11 以降、macOS で Python 3.13 以降が必要です。`os.waitid` がない場合は、ファイルを作成する前に `python_unsupported` で停止します。組み込みライブラリはどちらの OS でも Python 3.11 以降で使えます。必要なのは Python 標準ライブラリだけです。実際の評価には、[バックエンドの仕様](docs/backends.md)に従って、利用する HTTP サービスまたはコマンドと、その設定ファイルを用意してください。

## はじめに

リポジトリのルートで実行します。[サンプル](examples/echo-adapter)は入力を評価せず、固定の回答を返します。ネットワーク接続は不要です。

```sh
umask 077
work=$(python3 -B -c 'import os,tempfile; print(os.path.realpath(tempfile.mkdtemp(prefix="judge-example-")))')
export JUDGE_CONFIG="$work/backends.json"
export JUDGE_BACKEND=demo
python3 -B -c 'import json,pathlib; print(json.dumps({"demo":{"type":"command","command":[str(pathlib.Path("examples/echo-adapter").resolve())],"model":"offline"}}))' > "$JUDGE_CONFIG"
bin/judge auth-check
session=$(bin/judge start | python3 -B -c 'import json,sys; print(json.load(sys.stdin)["session"])')
bin/judge status --session "$session"
```

`auth` は `not_required`、`reserved` は 0 になります。認証の確認では接続を試みません。サンプルに質問を送ります。

```sh
printf '%s\n' '{"state":"All checkouts fail.","questions":{"urgent":{"type":"noul","instructions":"Is this urgent?"}}}' |
  bin/judge ask --session "$session"
```

`answers.urgent.noul` は `0.5` になります。受領証の保存と検証については [CLI ガイド](docs/usage.md)を参照してください。

## リポジトリの構成

| パス | 内容 |
| --- | --- |
| [bin/judge](bin/judge) | CLI の起動ファイル |
| [judge/](judge/) | Python ライブラリ、CLI、ワーカー |
| [judge/cli_backends/](judge/cli_backends/) | バックエンドの設定と選択 |
| [examples/](examples/) | 固定の回答を返すオフラインのアダプタ |
| [docs/](docs/) | ガイドとリファレンス |
| [tests/](tests/) | オフラインテストとテストデータ |

## ドキュメント

- [構成図](docs/architecture.md) · [検証環境](docs/development.md#tested-environments)
- [CLI ガイド](docs/usage.md) · [バックエンド](docs/backends.md)
- [Python への組み込み](docs/embedding.md) · [記録と検証](docs/records.md)
- [開発とテスト](docs/development.md) · [脆弱性の非公開報告](SECURITY.md)

## ライセンス

[Apache-2.0](LICENSE) · [NOTICE](NOTICE)
