import discord
from discord.ext import commands, tasks
from discord import app_commands, ui
import asyncio
import datetime
import json
import os
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from flask import Flask, jsonify, redirect, render_template, request, session, url_for

# --------------------------------------------------
# Render無料プランでBotを常時稼働(スリープ防止)させるWebサーバー
# --------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))
app.secret_key = os.environ.get("WEB_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("DASHBOARD_BASE_URL", "").startswith("https://"),
)

web_sessions = {}
web_sessions_lock = threading.Lock()


def load_extra_admin_user_ids():
    user_ids = set()
    for value in os.environ.get("EXTRA_ADMIN_USER_IDS", "").split(","):
        value = value.strip()
        if not value:
            continue
        if not value.isascii() or not value.isdigit():
            raise ValueError("EXTRA_ADMIN_USER_IDS must contain comma-separated Discord user IDs.")
        user_ids.add(int(value))
    return user_ids


EXTRA_ADMIN_USER_IDS = load_extra_admin_user_ids()


def target_guild_id():
    configured_id = os.environ.get("DISCORD_GUILD_ID")
    if configured_id:
        try:
            return int(configured_id)
        except ValueError:
            return None
    if len(bot.guilds) == 1:
        return bot.guilds[0].id
    return None


def get_web_user():
    session_id = session.get("web_session_id")
    if not session_id:
        return None
    with web_sessions_lock:
        return web_sessions.get(session_id)


def discord_api_request(url, access_token=None, form_data=None):
    headers = {"User-Agent": "PuniPuniBotDashboard/1.0"}
    data = None
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    if form_data is not None:
        data = urllib.parse.urlencode(form_data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def require_api_user(admin=False):
    user = get_web_user()
    if not user:
        return None, (jsonify(error="Discordアカウントでログインしてください。"), 401)
    if admin and not user.get("is_admin"):
        return None, (jsonify(error="この操作にはサーバー管理権限が必要です。"), 403)
    if request.method == "POST" and request.headers.get("X-CSRF-Token") != user.get("csrf_token"):
        return None, (jsonify(error="リクエストを確認できませんでした。ページを再読み込みしてください。"), 400)
    return user, None


def run_bot_coroutine(coroutine):
    if not bot.is_ready():
        raise RuntimeError("BotがDiscordに接続されていません。")
    return asyncio.run_coroutine_threadsafe(coroutine, bot.loop).result(timeout=20)


@app.route("/")
def home():
    user = get_web_user()
    guild = bot.get_guild(target_guild_id()) if target_guild_id() else None
    return render_template(
        "dashboard.html",
        user=user,
        server_name=guild.name if guild else "サーバー未接続",
        csrf_token=user.get("csrf_token", "") if user else "",
    )


@app.route("/healthz")
def health_check():
    return "PuniPuni Bot is running!"


@app.route("/auth/login")
def auth_login():
    client_id = os.environ.get("DISCORD_CLIENT_ID")
    base_url = os.environ.get("DASHBOARD_BASE_URL", "").rstrip("/")
    if not client_id or not base_url:
        return "DISCORD_CLIENT_ID と DASHBOARD_BASE_URL を設定してください。", 503
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": f"{base_url}/auth/callback",
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return redirect(f"https://discord.com/oauth2/authorize?{params}")


@app.route("/auth/callback")
def auth_callback():
    expected_state = session.pop("oauth_state", None)
    if not expected_state or not secrets.compare_digest(expected_state, request.args.get("state", "")):
        return "ログイン状態を確認できませんでした。もう一度お試しください。", 400
    if request.args.get("error"):
        return "Discordログインがキャンセルされました。", 400

    client_id = os.environ.get("DISCORD_CLIENT_ID")
    client_secret = os.environ.get("DISCORD_CLIENT_SECRET")
    base_url = os.environ.get("DASHBOARD_BASE_URL", "").rstrip("/")
    if not client_id or not client_secret or not base_url:
        return "Discord OAuth2の環境変数が不足しています。", 503

    try:
        token_data = discord_api_request(
            "https://discord.com/api/oauth2/token",
            form_data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "authorization_code",
                "code": request.args.get("code", ""),
                "redirect_uri": f"{base_url}/auth/callback",
            },
        )
        access_token = token_data["access_token"]
        profile = discord_api_request("https://discord.com/api/users/@me", access_token)
        guilds = discord_api_request("https://discord.com/api/users/@me/guilds", access_token)
    except (urllib.error.URLError, KeyError, ValueError) as error:
        app.logger.warning("Discord OAuth2 failed: %s", error)
        return "Discordログインに失敗しました。設定を確認して再度お試しください。", 502

    server_id = target_guild_id()
    membership = next((item for item in guilds if item.get("id") == str(server_id)), None)
    if not membership:
        return "Botの対象サーバーに参加しているDiscordアカウントでログインしてください。", 403

    permissions = int(membership.get("permissions", "0"))
    is_admin = int(profile["id"]) in EXTRA_ADMIN_USER_IDS or membership.get("owner", False) or any(
        permissions & flag for flag in (8, 16, 32, 8192)
    )
    session_id = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    avatar = profile.get("avatar")
    user = {
        "id": int(profile["id"]),
        "name": profile.get("global_name") or profile.get("username", "Discord user"),
        "avatar_url": f"https://cdn.discordapp.com/avatars/{profile['id']}/{avatar}.png" if avatar else None,
        "is_admin": is_admin,
        "csrf_token": csrf_token,
    }
    with web_sessions_lock:
        web_sessions[session_id] = user
    session.clear()
    session["web_session_id"] = session_id
    return redirect(url_for("home"))


@app.route("/api/dashboard")
def dashboard_data():
    user, error = require_api_user()
    if error:
        return error
    guild_id = target_guild_id()
    guild = bot.get_guild(guild_id) if guild_id else None
    channels = []
    if guild and user["is_admin"]:
        channels = [{"id": str(channel.id), "name": channel.name} for channel in guild.text_channels]
    profile = db["user_profiles"].get(user["id"], {})
    requests_list = [
        {
            "level": item["level"],
            "date": f"{item.get('date_str', '')} {item['start_time_str']}",
            "author": item.get("author_name", ""),
            "participants": len(item["first_hits"]) + len(item["full_hits"]),
        }
        for item in sorted(db["help_requests"].values(), key=lambda entry: entry.get("sort_dt", datetime.datetime.min))
    ]
    return jsonify(
        is_admin=user["is_admin"],
        event_active=db["event_active"],
        channels=channels,
        profile=profile,
        requests=requests_list,
        settings={
            "panel_channel_id": db["panel_channel_id"],
            "log_channel_id": db["log_channel_id"],
            "request_channel_id": db["request_channel_id"],
        },
    )


@app.route("/api/profile", methods=["POST"])
def save_profile():
    user, error = require_api_user()
    if error:
        return error
    values = request.get_json(silent=True) or {}
    profile = {
        "tokko": str(values.get("tokko", "")).strip()[:100],
        "avg_damage": str(values.get("avg_damage", "")).strip()[:100],
        "friend_code": str(values.get("friend_code", "")).strip()[:20],
    }
    if not all(profile.values()):
        return jsonify(error="特攻、平均ダメージ、フレンドコードを入力してください。"), 400
    db["user_profiles"][user["id"]] = profile
    return jsonify(message="プロフィールを保存しました。")


async def publish_web_request(user, level, start_dt, memo):
    guild_id = target_guild_id()
    guild = bot.get_guild(guild_id) if guild_id else None
    if not guild:
        raise RuntimeError("Botが対象サーバーに接続されていません。")
    channel_id = db.get("request_channel_id")
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel is None:
        channel = guild.get_channel(db.get("panel_channel_id")) if db.get("panel_channel_id") else None
    if channel is None:
        raise RuntimeError("管理者が募集送信先チャンネルを設定していません。")

    now = datetime.datetime.now()
    formatted_date = f"{start_dt.month:02d}/{start_dt.day:02d}"
    formatted_time = f"{start_dt.hour:02d}:{start_dt.minute:02d}"
    profile = db["user_profiles"].get(user["id"], {})
    friend_code = profile.get("friend_code", "未登録")

    embed = discord.Embed(title=f"🔴 【お助け募集】レベル: {level}", color=discord.Color.red())
    embed.add_field(name="👑 依頼者", value=f"<@{user['id']}>", inline=True)
    embed.add_field(name="👾 対象レベル", value=level, inline=True)
    embed.add_field(name="🔑 フレンドコード", value=f"`{friend_code}`", inline=True)
    embed.add_field(name="📅 日時", value=f"{formatted_date} {formatted_time}", inline=False)
    if memo:
        embed.add_field(name="📝 メモ", value=memo, inline=False)
    embed.add_field(name="👥 現在の参加予定 (0名)", value="まだ参加者はいません", inline=False)

    message = await channel.send(embed=embed, view=HelpCardView(author_id=user["id"]))
    db["help_requests"][message.id] = {
        "author_id": user["id"],
        "author_name": user["name"],
        "channel_id": channel.id,
        "level": level,
        "date_str": formatted_date,
        "start_time_str": formatted_time,
        "sort_dt": start_dt,
        "memo": memo,
        "first_hits": [],
        "full_hits": [],
        "auto_completed": False,
        "created_at": now,
    }
    await update_and_send_auto_schedule(channel)
    return message.jump_url


@app.route("/api/requests", methods=["POST"])
def create_web_request():
    user, error = require_api_user()
    if error:
        return error
    if not db["event_active"]:
        return jsonify(error="現在イベント期間外です。管理者にイベント開始を依頼してください。"), 409
    values = request.get_json(silent=True) or {}
    level = str(values.get("level", "")).strip()[:50]
    date_value = str(values.get("date", "")).strip()
    time_value = str(values.get("time", "")).strip()
    memo = str(values.get("memo", "")).strip()[:500]
    try:
        if time_value:
            start_dt = datetime.datetime.strptime(
                f"{date_value} {time_value}",
                "%Y-%m-%d %H:%M",
            )
        else:
            parts = date_value.replace("　", " ").split()
            if len(parts) != 2:
                raise ValueError
            month, day = map(int, parts[0].split("/"))
            hour, minute = map(int, parts[1].split(":"))
            start_dt = datetime.datetime(datetime.datetime.now().year, month, day, hour, minute)
    except (ValueError, TypeError):
        return jsonify(error="開始日と時刻を正しく選択してください。"), 400
    if not level:
        return jsonify(error="対象レベルを入力してください。"), 400
    try:
        jump_url = run_bot_coroutine(publish_web_request(user, level, start_dt, memo))
    except (RuntimeError, TimeoutError, discord.DiscordException) as error:
        return jsonify(error=str(error)), 503
    return jsonify(message="お助け募集を送信しました。", jump_url=jump_url)


@app.route("/api/event", methods=["POST"])
def save_event_status():
    user, error = require_api_user(admin=True)
    if error:
        return error
    values = request.get_json(silent=True) or {}
    event_active = values.get("event_active")
    if not isinstance(event_active, bool):
        return jsonify(error="イベント受付の状態を指定してください。"), 400
    db["event_active"] = event_active
    return jsonify(message="イベント受付を開始しました。" if event_active else "イベント受付を停止しました。")


@app.route("/api/settings", methods=["POST"])
def save_settings():
    user, error = require_api_user(admin=True)
    if error:
        return error
    guild_id = target_guild_id()
    guild = bot.get_guild(guild_id) if guild_id else None
    if not guild:
        return jsonify(error="Botが対象サーバーに接続されていません。"), 503
    values = request.get_json(silent=True) or {}
    channel_values = {}
    for key in ("panel_channel_id", "log_channel_id", "request_channel_id"):
        raw_id = values.get(key)
        if key == "request_channel_id" and not raw_id:
            channel_values[key] = None
            continue
        try:
            channel = guild.get_channel(int(raw_id))
        except (TypeError, ValueError):
            channel = None
        if not isinstance(channel, discord.TextChannel):
            return jsonify(error="対象サーバーのテキストチャンネルをすべて選択してください。"), 400
        channel_values[key] = channel.id
    db.update(channel_values)
    return jsonify(message="設定を保存しました。")


@app.route("/api/logout", methods=["POST"])
def logout():
    user, error = require_api_user()
    if error:
        return error
    session_id = session.pop("web_session_id", None)
    with web_sessions_lock:
        web_sessions.pop(session_id, None)
    return jsonify(message="ログアウトしました。")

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
    "log_channel_id": None,        # 集計・通知用チャンネルID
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
    guild_id = target_guild_id()
    if (
        guild_id is not None
        and interaction.guild_id == guild_id
        and interaction.user.id in EXTRA_ADMIN_USER_IDS
    ):
        return True
    perms = interaction.user.guild_permissions
    return perms.administrator or perms.manage_channels or perms.manage_messages

async def admin_check(interaction: discord.Interaction) -> bool:
    if not is_admin(interaction):
        await interaction.response.send_message("❌ この操作にはサーバー管理権限、または登録済みの追加管理者権限が必要です。", ephemeral=True)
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
# UI: フレンドコードコピー用のビュー部品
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
            if not interaction.response.is_done():
                await interaction.response.send_message("✅ 討伐完了として処理しました。", ephemeral=True)
                return

        await interaction.followup.send("✅ 討伐完了として処理しました。", ephemeral=True)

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
@bot.tree.command(name="channel_settings", description="【管理者】パネル用・ログ用・募集用のチャンネルを設定します")
@app_commands.describe(
    panel_channel="お助け掲示板のパネルを置くチャンネル",
    log_channel="イベント終了時のランキング等を送信するチャンネル",
    request_channel="お助け募集カードが自動送信されるチャンネル（省略時は実行した部屋）"
)
async def set_channels(
    interaction: discord.Interaction, 
    panel_channel: discord.TextChannel,
    log_channel: discord.TextChannel,
    request_channel: discord.TextChannel = None
):
    if not await admin_check(interaction):
        return

    db["panel_channel_id"] = panel_channel.id
    db["log_channel_id"] = log_channel.id
    if request_channel:
        db["request_channel_id"] = request_channel.id

    req_ch_text = f"\n・お助け募集送信先: {request_channel.mention}" if request_channel else "\n・お助け募集送信先: 未設定（実行した部屋）"
    
    await interaction.response.send_message(
        f"✅ チャンネルを設定しました！\n・パネル設置先: {panel_channel.mention}\n・ログ用: {log_channel.mention}{req_ch_text}",
        ephemeral=True
    )

@bot.tree.command(name="setup_panel", description="【管理者】お助け募集パネルを設置します")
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

@bot.tree.command(name="start_event", description="【管理者】お助けイベント期間を開始し、集計データを初期化します")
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

@bot.tree.command(name="end_event", description="【管理者】お助けイベントを終了し、貢献度ランキングを表示します")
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

@bot.tree.command(name="schedule", description="現在残っているお助け予定を昇順で一覧表示します")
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

@bot.tree.command(name="manage_requests", description="【管理者】消えてしまったカード等、不要になったデータをメニューから選んで削除・整理します")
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
# 定時タスク: 30分経過後の自動討伐完了
# --------------------------------------------------
@tasks.loop(seconds=30)
async def check_auto_completion():
    now = datetime.datetime.now()
    for msg_id, data in list(db["help_requests"].items()):
        try:
            sort_dt: datetime.datetime = data.get("sort_dt")
            if not sort_dt:
                continue

            passed_seconds = (now - sort_dt).total_seconds()
            if passed_seconds >= 1800 and not data.get("auto_completed", False):
                data["auto_completed"] = True

                helpers = set(data["first_hits"] + data["full_hits"])
                for h in helpers:
                    db["help_counts"][h.id] = db["help_counts"].get(h.id, 0) + 1

                db["help_requests"].pop(msg_id, None)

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
    if not check_auto_completion.is_running():
        check_auto_completion.start()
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
