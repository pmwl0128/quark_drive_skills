<h1 align="center">Quark Drive Skills · クォークチャージ</h1>

<p align="center">
  <img alt="skills" src="https://img.shields.io/badge/skills-4-blue"/>
  <img alt="modes" src="https://img.shields.io/badge/single%20%26%20double-supported-success"/>
  <img alt="query" src="https://img.shields.io/badge/query-offline--first-success"/>
  <img alt="languages" src="https://img.shields.io/badge/names-zh%20%7C%20en%20%7C%20ja-orange"/>
  <img alt="agents" src="https://img.shields.io/badge/Claude%20Code%20%7C%20Codex-Agent%20Skills-blueviolet"/>
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green"/>
</p>

<p align="center">
  <b>環境スナップショット</b> · M-9 / M-D · 更新日 <b>2027-01-01</b>
</p>

<p align="center">
  <a href="README.md">English</a> | <a href="README_zh.md">中文</a> | <b>日本語</b>
</p>

<p align="center">
  <a href="https://champion.mpan.top">Quark Drive Webを開く</a> · <a href="https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest">配布ファイル</a>
</p>

---

Quark Drive Skills（クォークチャージ）は、『ポケモンチャンピオンズ』の構築作成と対戦準備を支援するツールセットです。AI アシスタントに手持ちの構築を渡してルール適合を確かめたり、実際の構築で使われている技・持ち物・特性の組み合わせを調べたり、メンバー変更や能力ポイント（SP、上限 66）の調整による対面変化を比較して選出シートにまとめたりできます。シングル・ダブルを分けて集計し、日本語・英語・中国語の名前検索に対応しています。

| やりたいこと | 始め方 |
|---|---|
| 環境や図鑑を調べる、ダメージ・素早さを計算する、被ダメージから相手の型を絞る | [Quark Drive Web](https://champion.mpan.top) を開きます。データの閲覧やブラウザ内での計算にログインは不要です。 |
| 手元の構築ファイルを読み込ませ、AI アシスタントと相談しながら構築を組む・直す | Claude Code や Codex など、ローカルで Python を実行できるアシスタントに 4 つのスキルと同階層の `quark_core/` を導入します。 |
| ブラウザ上でローカルの構築や計算履歴を管理し、アシスタントと連携して作業する | [Quark Drive Console](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest) をダウンロードします。スキルは同梱されており、閲覧と計算だけならアシスタントの設定は不要です。 |

## スキルの導入

**Python 3.10 以上**を用意してください。ターミナルを操作できるアシスタントには、次の依頼文をそのまま渡せます。

> https://github.com/pmwl0128/quark_drive_skills の `.agents/skills/` にある 4 つのスキルと同階層の共有パッケージ `quark_core/` を、このアシスタントのスキル用ディレクトリにインストールしてください。スキルを実行する Python 環境に `quickjs-ng>=0.15` を導入し、計算機の `schema`、現行ルール、ダブルの使用率上位 5 匹を確認してください。

**新規導入やアップデートの際は、4 つのスキルと共有パッケージ `quark_core/` を同じ版でそろえ、同じ親フォルダに並べて配置してください。** `quark_core/` は共有ランタイムであり 5 つ目のスキルではないため `SKILL.md` を含まず、アシスタントに認識されるスキルは 4 つになります。

- **Claude Code**：下記のプラグインコマンドを実行するか（`quark_core/` も自動で含まれます）、`.agents/skills/` 内の 5 つのフォルダを `~/.claude/skills/` にコピーします（リポジトリ内の `.claude/skills/` も同じ内容です）。旧プラグイン `pokemon-champions@pmwl` が残っている場合は先に `/plugin uninstall pokemon-champions@pmwl` で削除し、以降の更新は `/plugin marketplace update` で行えます。
- **Codex**：`.agents/skills/` 内の 5 つのフォルダを `~/.agents/skills/` にコピーします。
- **WorkBuddy・その他の対応アシスタント**：[WorkBuddy のアップロード手順](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Skills-Market)に従うか、[Skills CLI](https://github.com/vercel-labs/skills) 対応環境では `npx skills add pmwl0128/quark_drive_skills`（全体導入は `-g`）を実行します。これらの導入ツールは `SKILL.md` のあるフォルダだけをコピーするため、同じ版の `quark_core/` も親スキルフォルダへ手動で追加してください。

**Claude Code のプラグイン導入コマンド**

```text
/plugin marketplace add pmwl0128/quark_drive_skills
/plugin install quark-drive-skills@quark-drive
```

**計算ランタイムの導入と動作確認**

`quickjs-ng` は同梱の NCP 計算エンジンを Python 内で動かし、相手の型の推定にも使用します（未導入の場合、基本的なダメージ・素早さ計算は Node.js に切り替わります）。5 つのフォルダが並ぶ親ディレクトリで以下を実行し、導入と現行ルール・ダブル上位 5 匹の取得を確認してください。

```bash
python -m pip install "quickjs-ng>=0.15"
python ncp-damage-calculator/scripts/ncp-calc-api.py schema
python pokemon-champions-team/scripts/team.py inspect rules-facts --output json
python pokemon-champions-meta/scripts/meta_query.py ranking --format double --limit 5 --output json
```

## 手持ちの構築で試す

新しい会話を開き、Showdown 形式のテキストや JSON を貼り付けるか、ゲーム内のチーム画面スクリーンショット 2 枚（特性・技タブと能力タブ）を添付するか、ローカルのファイルを指定します。例えば構築を `team.txt` に保存し、順番に相談できます。

> 1. `team.txt` のダブル構築が現行ルールに適合しているか確認して。今の環境や上位構築でよく使われる型と照らし合わせて、特に重い相手を 2 匹挙げてほしい。
> 2. 6 匹のメンバーは変えずに、SP 配分をスキャンまたは 2 案比較して。どの相手に先手を取れるようになり、どの技を耐えられなくなるか教えて。
> 3. 送った相手の並びに対する 6→4 の選出シートを作って。選出パターンごとに誰がどの脅威を担当し、どこがまだ薄いかを整理して。

ゼロから組む場合は、対戦形式、軸にしたいポケモン、除外条件を伝えます。手持ちの個体だけで組みたい場合は所持リストを添えてその旨を指定してください。継続して使うプロジェクトでは [AGENTS.md](AGENTS.md) を作業フォルダに置き、Claude Code ではそれを参照する [CLAUDE.md](CLAUDE.md) も同じフォルダに置きます。アシスタントがツールを飛ばして回答した場合は、`pokemon-champions-team/SKILL.md` の手順どおりに検証するよう指示してください。

| スキル | 個別に聞けること |
|---|---|
| [pokemon-champions-dex](.agents/skills/pokemon-champions-dex/SKILL.md) | 種族値、タイプ、特性、道具、メガストーン、『ポケモンチャンピオンズ』での習得技、日・英・中の名前照合と条件逆引き。 |
| [pokemon-champions-meta](.agents/skills/pokemon-champions-meta/SKILL.md) | シングル・ダブル別の使用率、主な型と相方、推移、双方向の KO 関係、上位帯・大会の競技環境集計（`topmeta --scope high`）。 |
| [ncp-damage-calculator](.agents/skills/ncp-damage-calculator/SKILL.md) | ダメージ乱数と撃破率、耐久ライン、追い風・トリックルーム込みの行動順、実戦の被ダメージからの相手の型推定。 |
| [pokemon-champions-team](.agents/skills/pokemon-champions-team/SKILL.md) | 構築作成と入れ替え比較、ルール・役割診断、重み付き相手プールでの対面検証、役割分担の証跡、66-SP フロンティア調整、選出絞り込みと印刷対応の選出シート出力。 |

### 分析結果の読み方

- **ルール適合**：『ポケモンチャンピオンズ』の仕様で判定します。`valid` は確認項目に適合、`invalid` は違反あり、`unknown` は情報不足です。SP は各能力 0〜32、1 匹あたり合計 66 まで振ることができ、種族値や習得技は本編シリーズと異なる場合があります。
- **対面と役割分担**：使用率上位、出現頻度で重み付けした実戦プール（`field-buckets`）、または指定した相手の型で検証できます。双方の型・場の状態・行動順を確認してください。KO や静的 CHECK（および各枠の最小担当証跡 `slot_duty`）は指定条件での単発の攻防を示すもので、積み技や回復、サイクル戦の展開までは保証しません。
- **SP 調整・選出・選出シート**：配分変更で素早さ・耐久・確定数の境界がどう変わるかを比較し、必須選出や対策対象でシングル 6→3・ダブル 6→4 の選出を絞り込み、データ更新日の透かし入り選出シートを出力して実戦で確かめられます。

## オンライン版とローカル版

| 機能 | Quark Drive Web | Quark Drive Console |
|---|---|---|
| 環境・競技環境、図鑑、ダメージ・素早さ、型の推定、対面表、選出シート印刷 | オンラインで利用 | ローカルで利用 |
| ゲーム内チーム画面（2 枚）の画像取り込み | 対応 | 対応 |
| 構築ライブラリ、ポケモンボックス、計算・対面履歴 | 使用中のブラウザに保存 | ローカルのワークスペースに保存 |
| 66-SP フロンティアスキャンと厳密な SP 調整 | 公開範囲と利用枠による | ローカルで制限なく計算 |
| AI 質問・構築ウィザード・構築診断 | オンライン機能と利用枠による | 自分で設定したローカルアシスタントを利用 |
| 会話の引き継ぎ、確認質問への回答、変更案の承認 | 非対応 | セッション画面で対応 |

### ローカル版を起動する

[Quark_Drive_Web.zip](https://github.com/pmwl0128/quark_drive_skills/releases/download/data-latest/Quark_Drive_Web.zip) をダウンロードして展開し、そのフォルダでターミナルを開きます。ビルド済みパッケージには Python 3.10 以上が必要で、Node.js は不要です。

Windows PowerShell：

```powershell
python -m pip install -r requirements-runtime.txt
.\start-local.ps1
```

Linux / macOS：

```bash
python3 -m pip install -r requirements-runtime.txt
chmod +x start-local.sh
./start-local.sh
```

起動時に表示される `http://127.0.0.1:<port>/` をブラウザで開いてください。ポート番号は `~/.pokemon-champions/config.env`（旧 `pc.env` 互換）の `PCUI_LOCAL_PORT` で変更できます。

アシスタントとセッション連携する場合は、ホーム画面の案内に従って `python bridge/pcui install-agent`（Codex は `--target codex` を追加）を実行します。セッション画面の引き継ぎ文をアシスタントに送ると、同じ画面で質問への回答、変更案の承認、検証結果の確認を行えます。MCP クライアントを使う場合は `python bridge/pcui mcp --print-config` で Claude Code と Codex の登録設定を表示できます。

<details>
<summary>ソースからビルドする場合</summary>

Python 3.10 以上と、リリース検証と同じ Node.js 22 を用意します。

```powershell
git clone https://github.com/pmwl0128/quark_drive_skills.git
Set-Location .\quark_drive_skills
python -m pip install -r frontend/requirements-ui.txt
.\frontend\build-ui.ps1
.\frontend\start-ui.ps1
```

Linux / macOS では `frontend/build-ui.sh` と `frontend/start-ui.sh` に実行権限を付けて実行します。ビルドスクリプトが npm 依存関係の導入、表示用データ投影の生成、UI のビルドを行います。bridge、スキル、データ投影、UI は同じリビジョンでそろえてください。

</details>

### 保存先・プライバシー・更新

ローカルサービスは標準で `127.0.0.1` のみを待ち受け、閲覧や計算にモデルの API キーは不要です。ワークスペースは配布パッケージでは `~/.pokemon-champions/workspace`、ソース起動では起動ディレクトリ配下の `storage/` に保存され、「ストレージ」画面から移動できます。バックアップ時はサービスを停止してからフォルダ全体をコピーしてください。

Quark Drive Web のオンライン AI 機能では、入力した質問や構築情報をサービスへ送信します。ローカルでツールを実行する場合も、アシスタント自身の通信先は利用するモデル提供元とクライアント設定に従います。

配布パッケージを更新するときは、新しいアーカイブを別のフォルダへ展開してください（旧アプリのフォルダ内にワークスペースを置いていた場合は、削除前に移動します）。ソース版はリポジトリを更新してからビルド・起動スクリプトを再実行し、生成物の一部だけを上書きしないでください。

## データの更新日と配布物

ページ上部のバッジに、リポジトリ同梱データのシーズン、ルール、更新日を表示しています。通常の照会は同梱データをオフラインで読み込み、シングルとダブルを分けて扱います。同梱の使用率と対面キャッシュは現行シーズン・ルールを対象とし（過去の環境スナップショットは以前の GitHub Release に保存）、実戦構築ライブラリはルールごとの区分を保ったまま現行ルールと分離して参照します。使用率と KO 記録は取得日が異なる場合があり（シングルの KO に同シーズンの以前のスナップショットを保持する場合を含む）、KO 一覧の数字は勝率や撃破確率ではなく順位を表します。

[data-latest](https://github.com/pmwl0128/quark_drive_skills/releases/tag/data-latest) の `Quark_Drive_Web.zip` は全体リリースごとに差し替えられます。スキルのデータのみを更新した際は配布 zip が変わらないため、画面の設定パネルでデータの更新日を確認してください。

### 参照元・謝辞

| 用途 | 参照元 |
|---|---|
| 環境データ | シングル・ダブルの使用率、主な型、KO 記録は [Silph Scope](https://silph-scope.com/) を参照。使用率の予備参照元は [ChampionsBattleData](https://championsbattledata.com/)、[PokeChamp DB](https://pokechamdb.com/)、[GameWith](https://gamewith.jp/)、ダブルの KO 記録の予備参照元は [MetaRoll](https://metaroll.app/ladder) です。 |
| 図鑑・名称 | [Serebii](https://www.serebii.net/)、[52Poke](https://wiki.52poke.com/)、[PokéAPI](https://pokeapi.co/) |
| 計算エンジン | [NCP VGC Damage Calculator](https://github.com/nerd-of-now/NCP-VGC-Damage-Calculator) のコアを同梱し、[smogon/damage-calc](https://github.com/smogon/damage-calc) と独立に照合 |
| シングルの構築例 | [ポケモン徹底攻略](https://yakkun.com/)、[OP.GG](https://op.gg/)、[GameWith](https://gamewith.jp/)、[Game8](https://game8.jp/)、[POCH](https://poch.ms/en) |
| ダブルの構築例 | [Limitless](https://play.limitlesstcg.com/)、[Nimbasa City Post](https://www.nimbasacitypost.com/)、[VGCPastes / Pokepaste](https://pokepast.es/) |
| シングル・ダブル構築記事 | [PokeSol](https://pokesol.app/) |

データやツールを公開している開発者、大会運営者、コミュニティの皆さまに感謝いたします。配布物には整理・匿名化済みの照会用データのみを含み、収集時の生キャッシュは含みません。

## ライセンス

本プロジェクトは [MIT ライセンス](LICENSE) のもとで公開しています。第三者コンポーネントのライセンスと帰属表示については [NCP 計算機の上流ライセンス](.agents/skills/ncp-damage-calculator/references/upstream-LICENSE)および [NOTICE](NOTICE) をご覧ください。

Pokémon およびキャラクター名は Nintendo / Creatures Inc. / GAME FREAK inc. の商標です。本プロジェクトは非公式のファンメイドツールであり、各社との提携・承認関係はありません。
