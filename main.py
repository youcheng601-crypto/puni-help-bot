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
    "log_channel_id": None,        # 集計・通知用チャンネルID（デフォルトの通知先）
    "reminder_channel_id": None,   # 5分前通知専用のチャンネルID
    "request_channel_id": None,    # 募集カード送信先チャンネルID
    "event_active": False,         # イベント中かどうか
    "help_requests": {},           # 募集データ {message_id: data}
    "user_profiles": {},           # ユーザー情報 {user_id: {tokko: str, avg_damage: str, friend_code: str}}
    "help_counts": {},             # お助け達成カウント {user_id: count}
    "latest_schedule_msg_ids": {}, # チャンネルごとの直近スケジュールパネルメッセージID {channel_id: message_id}
}

# --------------------------------------------------
# 共通チェック関数（管理者権限）
# --------------------------------------------------
def is_admin(interaction: discord.Interaction) -> bool:
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_channels or perms.manage_messages

async def admin_check(interaction: discord.Interaction) -> bool:
    if not is_admin(interaction):
        await interaction.response.send_message("❌ このコマンドは管理者、または「チャンネルの管理(作成など)」「メッセージの管理(削除など)」の権限を持つ人のみ使用できます。", ephemeral=True)
        return False
    return True

# --------------------------------------------------
# UI: 特攻・平均ダメージ・フレンドコード登録モーダル
# --------------------------------------------------
class ProfileModal(ui.Modal, title="自分のステータス・フレコ登録"):
    tokko = ui.TextInput(label="特攻キャラクターの所持状況", placeholder="例: 覚醒エルゼメキア所持 / 特攻なし", required=True)
    avg_damage = ui.TextInput(label="平均ダメージ", placeholder="例: フルで約50万 / 10万程度", required=True)
    friend_code = ui.TextInput(label="フレンドコード", placeholder="例: abc12345 (半角英数字)", required=True, max_length=20)

    async def on_submit(self, interaction: discord.Interaction):
        user_id = interaction.user.id
        db["user_profiles"][user_id] = {
            "tokko": self.tokko.value,
            "avg_damage": self.avg_damage.value,
            "friend_code": self.friend_code.value
        }
        await interaction.response.send_message("✅ ステータスとフレンドコードを更新しました！募集カード参加時に反映されます。", ephemeral=True)

# --------------------------------------------------
# UI: お助け募集作成モーダル
# --------------------------------------------------
class HelpRequestModal(ui.Modal, title="お助け募集の作成"):
    boss_level = ui.TextInput(label="対象レベル", placeholder="例: Lv10", required=True)
    start_datetime_str = ui.TextInput(label="開始日時（月日と時間）", placeholder="例: 08/08 21:30 または 8/8 21:30", required=True)
    memo = ui.TextInput(label="メモ（任意）", placeholder="例: 初手打てる方お願いします！", style=discord.TextStyle.paragraph, required=False)

    async def on_submit(self, interaction: discord.Interaction):
        if not db["event_active"]:
            await interaction.response.send_message("⚠️ 現在イベント期間外です。管理者が `/開始` コマンドを実行するまで募集できません。", ephemeral=True)
            return

        raw_dt = self.start_datetime_str.value.strip()
        try:
            parts = raw_dt.replace("　", " ").split()
            if len(parts) != 2:
                raise ValueError("Format error")
            
            date_part, time_part = parts[0], parts[1]
            
            date_sub = date_part.split("/")
            if len(date_sub) != 2:
                raise ValueError("Date format error")
            month = int(date_sub[0])
            day = int(date_sub[1])

            time_sub = time_part.split(":")
            if len(time_sub) != 2:
                raise ValueError("Time format error")
            hour = int(time_sub[0])
            minute = int(time_sub[1])

            formatted_date = f"{month:02d}/{day:02d}"
            formatted_time = f"{hour:02d}:{minute:02d}"
            
            now = datetime.datetime.now()
            sort_dt = datetime.datetime(now.year, month, day, hour, minute)
        except Exception:
            await interaction.response.send_message("❌ 日時の形式が正しくありません。「`8/8 21:30`」または「`08/08 21:30`」のように半角で入力してください。", ephemeral=True)
            return

        user = interaction.user
        profile = db["user_profiles"].get(user.id, {})
        friend_code = profile.get("friend_code", "未登録")

        embed = discord.Embed(
            title=f"🔴 【お助け募集】レベル: {self.boss_level.value}",
            color=discord.Color.red()
        )
        embed.add_field(name="👑 依頼者", value=user.mention, inline=True)
        embed.add_field(name="👾 対象レベル", value=self.boss_level.value, inline=True)
        embed.add_field(name="🔑 フレンドコード", value=f"`{friend_code}`", inline=True)
        embed.add_field(name="📅 日時", value=f"{formatted_date} {formatted_time}", inline=False)
        
        if self.memo.value:
            embed.add_field(name="📝 メモ", value=self.memo.value, inline=False)

        embed.add_field(name="👥 現在の参加予定 (0名)", value="まだ参加者はいません", inline=False)

        view = HelpCardView(author_id=user.id)
        
        target_channel_id = db.get("request_channel_id")
        target_channel = interaction.guild.get_channel(target_channel_id) if target_channel_id else interaction.channel

        msg = await target_channel.send(embed=embed, view=view)

        if target_channel != interaction.channel:
            await interaction.response.send_message(f"✅ {target_channel.mention} にお助け募集カードを送信しました！", ephemeral=True)
        else:
            await interaction.response.send_message("✅ お助け募集カードを作成しました！", ephemeral=True)

        db["help_requests"][msg.id] = {
            "author_id": user.id,
            "author_name": user.display_name,
            "channel_id": target_channel.id,
            "level": self.boss_level.value,
            "date_str": formatted_date,
            "start_time_str": formatted_time,
            "sort_dt": sort_dt,
            "memo": self.memo.value,
            "first_hits": [],     
            "full_hits": [],      
            "notified": False,
            "auto_completed": False,
            "created_at": datetime.datetime.now()
        }

        await update_and_send_auto_schedule(target_channel)

# --------------------------------------------------
# 自動スケジュール更新・再送信用の補助関数
# --------------------------------------------------
async def update_and_send_auto_schedule(channel: discord.TextChannel):
    if not db["help_requests"]:
        old_msg_id = db["latest_schedule_msg_ids"].get(channel.id)
        if old_msg_id:
            try:
                old_msg = await channel.fetch_message(old_msg_id)
                await old_msg.delete()
            except Exception:
                pass
            db["latest_schedule_msg_ids"].pop(channel.id, None)
        return

    embed = discord.Embed(
        title="📅 現在のお助けスケジュール一覧（自動更新）",
        color=discord.Color.green()
    )

    sorted_requests = sorted(db["help_requests"].items(), key=lambda x: x[1].get("sort_dt", datetime.datetime.min))

    for msg_id, data in sorted_requests:
        author = bot.get_user(data["author_id"])
        author_name = author.mention if author else data.get("author_name", "不明なユーザー")

        participants_cnt = len(data["first_hits"]) + len(data["full_hits"])
        
        channel_id = data.get("channel_id", channel.id)
        msg_jump_url = f"https://discord.com/channels/{channel.guild.id}/{channel_id}/{msg_id}"

        val = f"👑 依頼者: {author_name}\n📅 日時: {data.get('date_str', '')} {data['start_time_str']}\n👥 参加者: {participants_cnt}名\n🔗 [募集カードへ移動]({msg_jump_url})"
        if data["memo"]:
            val += f"\n📝 メモ: {data['memo']}"

        embed.add_field(name=f"👾 レベル: {data['level']}", value=val, inline=False)

    old_msg_id = db["latest_schedule_msg_ids"].get(channel.id)
    if old_msg_id:
        try:
            old_msg = await channel.fetch_message(old_msg_id)
            await old_msg.delete()
        except Exception:
            pass

    new_msg = await channel.send(embed=embed)
    db["latest_schedule_msg_ids"][channel.id] = new_msg.id

# --------------------------------------------------
# UI: フレンドコードコピー用のモーダル / ビュー部品
# --------------------------------------------------
class CopyFriendCodeView(ui.View):
    def __init__(self, friend_code: str):
        super().__init__(timeout=60)
        self.friend_code = friend_code

    @ui.button(label="📋 コピー用テキストを表示", style=discord.ButtonStyle.secondary)
    async def show_code(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message(
            f"下の枠内のテキストを長押しまたはタップしてコピーしてください！\n``` {self.friend_code} ```", 
            ephemeral=True
        )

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
        for i, field in enumerate(embed.fields):
            if "現在の参加予定" in field.name:
                embed.set_field_at(i, name=f"👥 現在の参加予定 ({total_count}名)", value=text, inline=False)
                break
        
        await interaction.message.edit(embed=embed)

    @ui.button(label="🥊 初手", style=discord.ButtonStyle.primary)
    async def hit_first(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        if not req_data:
            await interaction.response.send_message("⚠️ この募集データは見つからないか、すでに終了しています。", ephemeral=True)
            return

        user = interaction.user
        if user in req_data["full_hits"]:
            req_data["full_hits"].remove(user)
        if user not in req_data["first_hits"]:
            req_data["first_hits"].append(user)

        author_profile = db["user_profiles"].get(req_data["author_id"], {"friend_code": "未登録"})
        author_fc = author_profile.get("friend_code", "未登録")

        profile = db["user_profiles"].get(user.id, {"tokko": "未設定", "avg_damage": "未設定", "friend_code": "未設定"})
        
        view = CopyFriendCodeView(author_fc) if author_fc != "未登録" else None
        await interaction.response.send_message(
            f"✅ 「初手」で登録しました！\n"
            f"(特攻: {profile['tokko']} / ダメ: {profile['avg_damage']} / あなたのフレコ: `{profile['friend_code']}`)\n\n"
            f"👑 依頼者のフレンドコード: `{author_fc}`",
            view=view,
            ephemeral=True
        )
        await self.update_embed(interaction)

    @ui.button(label="💥 フル", style=discord.ButtonStyle.success)
    async def hit_full(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        if not req_data:
            await interaction.response.send_message("⚠️ この募集データは見つからないか、すでに終了しています。", ephemeral=True)
            return

        user = interaction.user
        if user in req_data["first_hits"]:
            req_data["first_hits"].remove(user)
        if user not in req_data["full_hits"]:
            req_data["full_hits"].append(user)

        author_profile = db["user_profiles"].get(req_data["author_id"], {"friend_code": "未登録"})
        author_fc = author_profile.get("friend_code", "未登録")

        profile = db["user_profiles"].get(user.id, {"tokko": "未設定", "avg_damage": "未設定", "friend_code": "未設定"})
        
        view = CopyFriendCodeView(author_fc) if author_fc != "未登録" else None
        await interaction.response.send_message(
            f"✅ 「フル」で登録しました！\n"
            f"(特攻: {profile['tokko']} / ダメ: {profile['avg_damage']} / あなたのフレコ: `{profile['friend_code']}`)\n\n"
            f"👑 依頼者のフレンドコード: `{author_fc}`",
            view=view,
            ephemeral=True
        )
        await self.update_embed(interaction)

    @ui.button(label="❌ 辞退する", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: ui.Button):
        req_data = db["help_requests"].get(interaction.message.id)
        if not req_data:
            await interaction.response.send_message("⚠️ この募集データは見つからないか、すでに終了しています。", ephemeral=True)
            return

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
        if interaction.user.id != self.author_id and not is_admin(interaction):
            await interaction.response.send_message("❌ 依頼取り消しは募集した本人または管理者のみ実行できます。", ephemeral=True)
            return

        if interaction.message.id in db["help_requests"]:
            del db["help_requests"][interaction.message.id]

        try:
            await interaction.message.delete()
        except Exception:
            pass
        await interaction.response.send_message("🗑️ お助け依頼を取り消しました。", ephemeral=True)

    @ui.button(label="✅ 討伐完了", style=discord.ButtonStyle.secondary)
    async def complete(self, interaction: discord.Interaction, button: ui.Button):
        if interaction.user.id != self.author_id and not is_admin(interaction):
            await interaction.response.send_message("❌ 討伐完了は依頼者本人または管理者のみ押せます。", ephemeral=True)
            return

        req_data = db["help_requests"].get(interaction.message.id)
        if req_data:
            helpers = set(req_data["first_hits"] + req_data["full_hits"])
            for h in helpers:
                db["help_counts"][h.id] = db["help_counts"].get(h.id, 0) + 1

            del db["help_requests"][interaction.message.id]

        try:
            embed = interaction.message.embeds[0]
            embed.title = "🎉 【討伐完了】お助けリクエスト"
            embed.color = discord.Color.green()

            for child in self.children:
                child.disabled = True

            await interaction.response.edit_message(embed=embed, view=self)
        except Exception:
            await interaction.response.send_message("✅ 討伐完了として処理しました。", ephemeral=True)

# --------------------------------------------------
# UI: パネル常駐ボタン View
# --------------------------------------------------
class PanelView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @ui.button(label="➕ お助けを募集する", style=discord.ButtonStyle.primary, custom_id="panel_request_btn")
    async def create_request(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(HelpRequestModal())

    @ui.button(label="📋 自分のステータス・フレコ登録", style=discord.ButtonStyle.secondary, custom_id="panel_profile_btn")
    async def register_profile(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_modal(ProfileModal())

# --------------------------------------------------
# UI: 管理用：募集削除ボタン付きセレクトメニュー・ビュー
# --------------------------------------------------
class ManageRequestsView(ui.View):
    def __init__(self, requests_dict):
        super().__init__(timeout=180)
        
        options = []
        for msg_id, data in list(requests_dict.items())[:25]:
            label = f"Lv:{data['level']} | 依頼者:{data.get('author_name', '不明')} | 時刻:{data['date_str']} {data['start_time_str']}"
            options.append(discord.SelectOption(
                label=label[:100], 
                value=str(msg_id), 
                description=f"ID末尾...{str(msg_id)[-4:]}"
            ))

        if options:
            self.add_item(ManageSelect(options))

class ManageSelect(ui.Select):
    def __init__(self, options):
        super().__init__(placeholder="🗑️ 削除・整理したい募集を選択してください", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        msg_id_str = self.values[0]
        msg_id_int = int(msg_id_str)

        if msg_id_int in db["help_requests"]:
            del db["help_requests"][msg_id_int]
            await interaction.response.send_message(f"🗑️ 選択された募集データをデータベースから削除しました！", ephemeral=True)
        else:
            await interaction.response.send_message(f"⚠️ すでに削除されているか、データが見つかりませんでした。", ephemeral=True)

# --------------------------------------------------
# アプリケーションコマンド（Slash Commands）
# --------------------------------------------------

@bot.tree.command(name="チャンネル設定", description="【管理者】パネル用・ログ用・通知用・募集用のチャンネルを設定します")
@app_commands.describe(
    パネル用="お助け掲示板のパネルを置くチャンネル",
    ログ集計用="イベント終了時のランキング等を送信するチャンネル",
    通知用チャンネル="5分前通知を送信する専用チャンネル（省略時はログ集計用を使用）",
    募集用チャンネル="お助け募集カードが自動送信されるチャンネル（省略時は実行した部屋）"
)
async def set_channels(
    interaction: discord.Interaction, 
    パネル用: discord.TextChannel, 
    ログ集計用: discord.TextChannel,
    通知用チャンネル: discord.TextChannel = None,
    募集用チャンネル: discord.TextChannel = None
):
    if not await admin_check(interaction):
        return

    db["panel_channel_id"] = パネル用.id
    db["log_channel_id"] = ログ集計用.id
    if 通知用チャンネル:
        db["reminder_channel_id"] = 通知用チャンネル.id
    if 募集用チャンネル:
        db["request_channel_id"] = 募集用チャンネル.id

    notif_text = f"\n・5分前通知送信先: {通知用チャンネル.mention}" if 通知用チャンネル else "\n・5分前通知送信先: ログ集計用（またはパネル用）を使用"
    req_ch_text = f"\n・お助け募集送信先: {募集用チャンネル.mention}" if 募集用チャンネル else "\n・お助け募集送信先: 未設定（実行した部屋）"
    
    await interaction.response.send_message(
        f"✅ チャンネルを設定しました！\n・パネル設置先: {パネル用.mention}\n・ログ・通知用: {ログ集計用.mention}{notif_text}{req_ch_text}",
        ephemeral=True
    )

@bot.tree.command(name="パネル設置", description="【管理者】お助け募集パネルを設置します")
async def setup_panel(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    embed = discord.Embed(
        title="🎮 妖怪ウォッチぷにぷに お助け掲示板",
        description="下のボタンからお助け募集の作成や、自身の特攻・フレンドコード登録ができます！",
        color=discord.Color.blue()
    )
    embed.add_field(name="📌 使い方", value="1. 事前に「ステータス・フレコ登録」をしておくとスムーズです。\n2. 「お助けを募集する」で日時等を登録してください。", inline=False)

    await interaction.channel.send(embed=embed, view=PanelView())
    await interaction.response.send_message("お助けパネルを設置しました！", ephemeral=True)

@bot.tree.command(name="開始", description="【管理者】お助けイベント期間を開始し、集計データを初期化します")
async def start_event(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    db["event_active"] = True
    db["help_counts"] = {}
    db["help_requests"] = {}
    db["latest_schedule_msg_ids"] = {}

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

@bot.tree.command(name="スケジュール", description="現在残っているお助け予定を昇順で一覧表示します")
async def show_schedule(interaction: discord.Interaction):
    if not db["help_requests"]:
        await interaction.response.send_message("📅 現在予定されているお助けはありません。", ephemeral=True)
        return

    embed = discord.Embed(
        title="📅 お助けスケジュール一覧",
        color=discord.Color.green()
    )

    sorted_requests = sorted(db["help_requests"].items(), key=lambda x: x[1].get("sort_dt", datetime.datetime.min))

    for msg_id, data in sorted_requests:
        author = bot.get_user(data["author_id"])
        if author:
            author_name = author.mention
        else:
            author_name = data.get("author_name", "不明なユーザー")

        participants_cnt = len(data["first_hits"]) + len(data["full_hits"])
        
        channel_id = data.get("channel_id", interaction.channel_id)
        msg_jump_url = f"https://discord.com/channels/{interaction.guild.id}/{channel_id}/{msg_id}"

        val = f"👑 依頼者: {author_name}\n📅 日時: {data.get('date_str', '')} {data['start_time_str']}\n👥 参加者: {participants_cnt}名\n🔗 [募集カードへ移動]({msg_jump_url})"
        if data["memo"]:
            val += f"\n📝 メモ: {data['memo']}"

        embed.add_field(name=f"👾 レベル: {data['level']}", value=val, inline=False)

    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="募集管理", description="【管理者】消えてしまったカード等、不要になったデータをメニューから選んで削除・整理します")
async def manage_requests(interaction: discord.Interaction):
    if not await admin_check(interaction):
        return

    if not db["help_requests"]:
        await interaction.response.send_message("📋 現在メモリ内に登録されている募集データはありません。", ephemeral=True)
        return

    view = ManageRequestsView(db["help_requests"])
    await interaction.response.send_message(
        "🛠️ **【募集データの管理・整理】**\n下のメニューから削除したい募集を選んでください。選択すると、データベースから即座に削除されます。",
        view=view,
        ephemeral=True
    )

# --------------------------------------------------
# 定時タスク: 5分前通知および30分経過後の自動討伐完了
# --------------------------------------------------
@tasks.loop(seconds=30)
async def check_reminders():
    now = datetime.datetime.now()
    for msg_id, data in list(db["help_requests"].items()):
        try:
            sort_dt: datetime.datetime = data.get("sort_dt")
            if not sort_dt:
                continue

            diff = (sort_dt - now).total_seconds()

            # ① 5分前通知（0秒〜300秒前、かつ未通知）
            if not data["notified"] and 0 <= diff <= 300:
                data["notified"] = True
                targets = set([data["author_id"]] + [u.id for u in data["first_hits"] + data["full_hits"]])
                mentions = " ".join([f"<@{uid}>" for uid in targets])

                channel_id = db.get("reminder_channel_id") or db.get("log_channel_id") or db.get("panel_channel_id")
                if channel_id:
                    channel = bot.get_channel(channel_id)
                    if channel:
                        msg_jump_url = f"https://discord.com/channels/{channel.guild.id}/{data.get('channel_id', channel.id)}/{msg_id}"
                        await channel.send(
                            f"⏰ **【まもなく開始！】**\n{mentions}\n"
                            f"📅 日時 `{data.get('date_str', '')} {data['start_time_str']}` から、レベル `{data['level']}` のお助けが始まります！\n"
                            f"🔗 [募集カードはこちら]({msg_jump_url})"
                        )

            # ② 開催時間から30分過ぎたら自動で討伐完了にする（メッセージのテキスト通知は送らない）
            passed_seconds = (now - sort_dt).total_seconds()
            if passed_seconds >= 1800 and not data.get("auto_completed", False):
                data["auto_completed"] = True

                # 参加してくれたメンバーにカウント加算
                helpers = set(data["first_hits"] + data["full_hits"])
                for h in helpers:
                    db["help_counts"][h.id] = db["help_counts"].get(h.id, 0) + 1

                # 募集データを削除
                db["help_requests"].pop(msg_id, None)

                # カードメッセージの見た目だけを討伐完了に変更
                channel_id = data.get("channel_id")
                if channel_id:
                    channel = bot.get_channel(channel_id)
                    if channel:
                        try:
                            msg = await channel.fetch_message(msg_id)
                            embed = msg.embeds[0]
                            embed.title = "🎉 【自動討伐完了】お助けリクエスト"
                            embed.color = discord.Color.green()
                            
                            view = HelpCardView(author_id=data["author_id"])
                            for child in view.children:
                                child.disabled = True

                            await msg.edit(embed=embed, view=view)
                        except Exception:
                            pass

                # スケジュール一覧を再更新
                if channel_id:
                    channel = bot.get_channel(channel_id)
                    if channel:
                        await update_and_send_auto_schedule(channel)

        except Exception:
            pass

# --------------------------------------------------
# Bot起動時処理
# --------------------------------------------------
@bot.event
async def on_ready():
    await bot.tree.sync()
    bot.add_view(PanelView())
    if not check_reminders.is_running():
        check_reminders.start()
    print(f"Logged in as {bot.user.name}")

# --------------------------------------------------
# 起動メイン処理
# --------------------------------------------------
if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()

    token = os.environ.get("DISCORD_BOT_TOKEN")
    if token:
        bot.run(token)
    else:
        print("エラー: DISCORD_BOT_TOKEN が環境変数に設定されていません。")
