import discord
from discord.ext import commands, tasks
from discord import app_commands, ui
import datetime
import os
import threading
from flask import Flask

# --------------------------------------------------
# Render無料プランでBotを常時稼働(スリープ防止)させるWebサーバー
# --------------------------------------------------
app = Flask(__name__)

@app.route('/')
def home():
    return "PuniPuni Bot is running!"

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

# --------------------------------------------------
# Botの基本設定
# --------------------------------------------------
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# インメモリデータストレージ
db = {
    "panel_channel_id": None,      # パネル設置チャンネルID
    "log_channel_id": None,        # 集計・通知チャンネルID
    "event_active": False,         # イベント中かどうか
    "help_requests": {},           # 募集データ {message_id: data}
    "user_profiles": {},           # ユーザー情報 {user_id: {tokko: str, avg_damage: str}}
    "help_counts": {},             # お助け達成カウント {user_id: count}
}

# --------------------------------------------------
# 共通チェック関数（管理者権限）
# --------------------------------------------------
def is_admin(interaction: discord.Interaction) -> bool:
    # 管理者権限、または「チャンネルの管理(作成など)」「メッセージの管理(削除など)」のいずれかを持っていればOKとする
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_channels or perms.manage_messages

async def admin_check(interaction: discord.Interaction) -> bool:
    if not is_admin(interaction):
        await interaction.response.send_message("❌ このコマンドは管理者、または「チャンネルの管理(作成など)」「メッセージの管理(削除など)」の権限を持つ人のみ使用できます。", ephemeral=True)
        return False
    return True

# --------------------------------------------------
# UI: 特攻・平均ダメージ登録モーダル
# --------------------------------------------------
class ProfileModal(ui.Modal, title="自分のステータス登録"):
    tokko = ui.TextInput(label="特攻キャラクターの所持状況", placeholder="例: 覚醒エルゼメキア所持 / 特攻なし", required=True)
    avg_damage = ui.TextInput(label="平均ダメージ", placeholder="例: フルコンボで約50万 / 10万程度", required=True)

    async def on_submit(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        db["user_profiles"][user_id] = {
            "tokko": self.tokko.value,
            "avg_damage": self.avg_damage.value
        }
        await interaction.response.send_message("✅ ステータスを更新しました！募集カード参加時に反映されます。", ephemeral=True)

# --------------------------------------------------
# UI: お助け募集作成モーダル
# --------------------------------------------------
class HelpRequestModal(ui.Modal, title="お助け募集の作成"):
    boss_level = ui.TextInput(label="対象レベル", placeholder="例: Lv10", required=True)
    start_time_str = ui.TextInput(label="開始予定時間", placeholder="例: 21:30 (半角数字推奨)", required=True)
    memo = ui.TextInput(label="メモ（任意）", placeholder="例: 初手打てる方お願いします！", style=discord.TextStyle.paragraph, required=False)

    async def on_submit(self, interaction: discord.Interaction):
        if not db["event_active"]:
            await interaction.response.send_message("⚠️ 現在イベント期間外です。管理者が `/開始` コマンドを実行するまで募集できません。", ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🔴 【お助け募集】レベル: {self.boss_level.value}",
            color=discord.Color.red()
        )
        embed.add_field(name="👑 依頼者", value=interaction.user.mention, inline=True)
        embed.add_field(name="👾 対象レベル", value=self.boss_level.value, inline=True)
        embed.add_field(name="⏰ 開始予定時刻", value=self.start_time_str.value, inline=False)
        
        if self.memo.value:
            embed.add_field(name="📝 メモ", value=self.memo.value, inline=False)

        embed.add_field(name="👥 現在の参加予定 (0名)", value="まだ参加者はいません", inline=False)

        view = HelpCardView(author_id=interaction.user.id)
        
        # 募集メッセージを送信
        await interaction.response.send_message(embed=embed, view=view)
        msg = await interaction.original_response()

        # データベースに記録
        db["help_requests"][msg.id] = {
            "author_id": interaction.user.id,
            "level": self.boss_level.value,
            "start_time_str": self.start_time_str.value,
            "memo": self.memo.value,
            "first_hits": [],     # 初手担当
            "full_hits": [],      # フル担当
            "notified": False,    # リマインド送信済みフラグ
            "created_at": datetime.datetime.now()
        }

# --------------------------------------------------
# UI: 募集カード用アクションボタン
# --------------------------------------------------
class HelpCardView(ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=None)
        self.author_id = author_id

    async def update_embed(self, interaction: discord.Interaction):
        req_data = db["help_requests"].get(interaction.message.id)
        if not req_data:
            return

        first_list = req_data["first_hits"]
        full_list = req_data["full_hits"]

        total_count = len(first_list) + len(full_list)

        text = ""
        if first_list:
            text += "**【初手】**\n" + "\n".join([f"・{u.mention}" for u in first_list]) + "\n"
        if full_list:
            text += "**【フル】**\n" + "\n".join([f"・{u.mention}" for u in full_list]) + "\n"

        if not text:
            text = "まだ参加者はいません"

        embed = interaction.message.embeds[0]
        embed.set_field_at(4, name=f"👥 現在の参加予定 ({total_count}名)", value=text, inline=False)
        await interaction.message.edit(embed=embed)

    @ui.button(label="🥊 初手", style=discord.ButtonStyle.primary)
    async def hit_first(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        user = interaction.user

        if user in req_data["full_hits"]:
            req_data["full_hits"].remove(user)
        if user not in req_data["first_hits"]:
            req_data["first_hits"].append(user)

        profile = db["user_profiles"].get(user.id, {"tokko": "未設定", "avg_damage": "未設定"})
        await interaction.response.send_message(
            f"✅ 「初手」で登録しました！\n(あなたの特攻: {profile['tokko']} / 平均ダメ: {profile['avg_damage']})",
            ephemeral=True
        )
        await self.update_embed(interaction)

    @ui.button(label="💥 フル", style=discord.ButtonStyle.success)
    async def hit_full(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        user = interaction.user

        if user in req_data["first_hits"]:
            req_data["first_hits"].remove(user)
        if user not in req_data["full_hits"]:
            req_data["full_hits"].append(user)

        profile = db["user_profiles"].get(user.id, {"tokko": "未設定", "avg_damage": "未設定"})
        await interaction.response.send_message(
            f"✅ 「フル」で登録しました！\n(あなたの特攻: {profile['tokko']} / 平均ダメ: {profile['avg_damage']})",
            ephemeral=True
        )
        await self.update_embed(interaction)

    @ui.button(label="❌ 辞退する", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        user = interaction.user

        changed = False
        if user in req_data["first_hits"]:
            req_data["first_hits"].remove(user)
            changed = True
        if user in req_data["full_hits"]:
            req_data["full_hits"].remove(user)
            changed = True

        if changed:
            await interaction.response.send_message("❌ 参加を辞退しました。", ephemeral=True)
            await self.update_embed(interaction)
        else:
            await interaction.response.send_message("参加登録されていません。", ephemeral=True)

    @ui.button(label="🗑️ 依頼を取り消す", style=discord.ButtonStyle.danger)
    async def cancel_request(self, interaction: discord.Interaction, button: ui.Button):
        # 依頼者本人のみ削除可能
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ 依頼取り消しは募集した本人のみ実行できます。", ephemeral=True)
            return

        if interaction.message.id in db["help_requests"]:
            del db["help_requests"][interaction.message.id]

        await interaction.message.delete()
        await interaction.response.send_message("🗑️ お助け依頼を取り消しました。", ephemeral=True)

    @ui.button(label="✅ 討伐完了", style=discord.ButtonStyle.secondary)
    async def complete(self, interaction: discord.Interaction, button: ui.Button):
        # 依頼者または管理者のみ完了可能
        if interaction.user.id != self.author_id and not is_admin(interaction):
            await interaction.response.send_message("❌ 討伐完了は依頼者本人または管理者のみ押せます。", ephemeral=True)
            return

        req_data = db["help_requests"].get(interaction.message.id)
        if req_data:
            # 手伝ってくれたメンバーにカウント加算
            helpers = set(req_data["first_hits"] + req_data["full_hits"])
            for h in helpers:
                db["help_counts"][h.id] = db["help_counts"].get(h.id, 0) + 1

            del db["help_requests"][interaction.message.id]

        embed = interaction.message.embeds[0]
        embed.title = "🎉 【討伐完了】お助けリクエスト"
        embed.color = discord.Color.green()

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.followup.send("お疲れ様でした！討伐完了として記録しました。")

# --------------------------------------------------
# UI: パネル常駐ボタン View
# --------------------------------------------------
class PanelView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="➕ お助けを募集する", style=discord.ButtonStyle.primary, custom_id="panel_request_btn")
    async def create_request(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(HelpRequestModal())

    @ui.button(label="📋 自分のステータス（特攻・ダメ）登録", style=discord.ButtonStyle.secondary, custom_id="panel_profile_btn")
    async def register_profile(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(ProfileModal())

# --------------------------------------------------
# アプリケーションコマンド（Slash Commands）
# --------------------------------------------------

@bot.tree.command(name="チャンネル設定", description="【管理者】パネル用・ログ用のチャンネルを設定します")
async def set_channels(interaction: discord.Interaction, パネル用: discord.TextChannel, ログ集計用: discord.TextChannel):
    if not await admin_check(interaction):
        return

    db["panel_channel_id"] = パネル用.id
    db["log_channel_id"] = ログ集計用.id

    await interaction.response.send_message(
        f"✅ チャンネルを設定しました！\n・パネル設置先: {パネル用.mention}\n・ログ・通知用: {ログ集計用.mention}",
        ephemeral=True
    )

@bot.tree.command(name="パネル設置", description="【管理者】お助け募集パネルを設置します")
async def setup_panel(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    embed = discord.Embed(
        title="🎮 妖怪ウォッチぷにぷに お助け掲示板",
        description="下のボタンからお助け募集の作成や、自身の特攻ステータス登録ができます！",
        color=discord.Color.blue()
    )
    embed.add_field(name="📌 使い方", value="1. 事前に「ステータス登録」をしておくとスムーズです。\n2. 「お助けを募集する」で開始時間等を登録してください。", inline=False)

    await interaction.channel.send(embed=embed, view=PanelView())
    await interaction.response.send_message("お助けパネルを設置しました！", ephemeral=True)

@bot.tree.command(name="開始", description="【管理者】お助けイベント期間を開始し、集計データを初期化します")
async def start_event(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    db["event_active"] = True
    db["help_counts"] = {}
    db["help_requests"] = {}

    embed = discord.Embed(
        title="⚔️ お助けイベントが開始されました！",
        description="募集パネルよりお助け依頼の登録が可能です。みんなで協力してクリアを目指しましょう！",
        color=discord.Color.gold()
    )
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="終了", description="【管理者】お助けイベントを終了し、貢献度ランキングを表示します")
async def end_event(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    db["event_active"] = False

    embed = discord.Embed(
        title="🏆 お助けイベント終了・結果発表",
        description="今回のイベント期間中のお助け達成回数ランキングです！ご協力ありがとうございました！",
        color=discord.Color.purple()
    )

    if db["help_counts"]:
        # 回数順にソート
        sorted_counts = sorted(db["help_counts"].items(), key=lambda x: x[1], reverse=True)
        ranking_text = ""
        for rank, (user_id, count) in enumerate(sorted_counts, start=1):
            user = bot.get_user(user_id)
            name = user.mention if user else f"ID:{user_id}"
            ranking_text += f"**{rank}位**: {name} - {count} 回\n"
        embed.add_field(name="📊 お助け回数一覧", value=ranking_text, inline=False)
    else:
        embed.add_field(name="📊 お助け回数一覧", value="記録されたお助けはありませんでした。", inline=False)

    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="スケジュール", description="現在残っているお助け予定を一覧で表示します")
async def show_schedule(interaction: discord.Interaction):
    if not db["help_requests"]:
        await interaction.response.send_message("📅 現在予定されているお助けはありません。", ephemeral=True)
        return

    embed = discord.Embed(
        title="📅 お助けスケジュール一覧",
        color=discord.Color.green()
    )

    for msg_id, data in db["help_requests"].items():
        author = bot.get_user(data["author_id"])
        author_name = author.mention if author else "不明"
        participants_cnt = len(data["first_hits"]) + len(data["full_hits"])

        val = f"👑 依頼者: {author_name}\n⏰ 時間: {data['start_time_str']}\n👥 参加者: {participants_cnt}名"
        if data["memo"]:
            val += f"\n📝 メモ: {data['memo']}"

        embed.add_field(name=f"👾 レベル: {data['level']}", value=val, inline=False)

    await interaction.response.send_message(embed=embed)

# --------------------------------------------------
# 定時タスク: 5分前通知（リマインダー）機能
# --------------------------------------------------
@tasks.loop(seconds=30)
async def check_reminders():
    now = datetime.datetime.now()
    # 時間文字列の解析および5分前判定のロジック
    # (実装を安定させるため、開始予定時間を単純計算可能なケースでリマインド)
    for msg_id, data in list(db["help_requests"].items()):
        if data["notified"]:
            continue

        # 簡易的に開始時刻（HH:MM表記想定）を計算
        try:
            time_parts = data["start_time_str"].split(":")
            if len(time_parts) == 2:
                target_hour = int(time_parts[0])
                target_min = int(time_parts[1])
                target_time = now.replace(hour=target_hour, minute=target_min, second=0)

                # 5分前を切っているか判定
                diff = (target_time - now).total_seconds()
                if 0 <= diff <= 300: # 5分以内
                    data["notified"] = True
                    # 通知送信
                    targets = set([data["author_id"]] + [u.id for u in data["first_hits"] + data["full_hits"]])
                    mentions = " ".join([f"<@{uid}>" for uid in targets])

                    channel_id = db["log_channel_id"] or db["panel_channel_id"]
                    if channel_id:
                        channel = bot.get_channel(channel_id)
                        if channel:
                            await channel.send(
                                f"⏰ **【まもなく開始！】**\n{mentions}\n"
                                f"レベル `{data['level']}` のお助け開始5分前になりました！準備をお願いします！"
                            )
        except Exception:
            pass # フォーマットが異なる場合は自動スキップ

# --------------------------------------------------
# Bot起動時処理
# --------------------------------------------------
@bot.event
async def on_ready():
    # スラッシュコマンドの同期
    await bot.tree.sync()
    # 永続的なViewの登録
    bot.add_view(PanelView())
    # リマインダータスクの開始
    if not check_reminders.is_running():
        check_reminders.start()
    print(f"Logged in as {bot.user.name}")

# --------------------------------------------------
# 起動メイン処理
# --------------------------------------------------
if __name__ == "__main__":
    # Webサーバーを別スレッドで開始
    threading.Thread(target=run_flask, daemon=True).start()

    # Discord Botの起動
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if token:
        bot.run(token)
    else:
        print("エラー: DISCORD_BOT_TOKEN が環境変数に設定されていません。")
