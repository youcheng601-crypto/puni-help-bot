# ... existing code ...
# インメモリデータストレージ
db = {
    "panel_channel_id": None,      # パネル設置チャンネルID
    "log_channel_id": None,        # 集計・通知用チャンネルID（デフォルトの通知先）
    "request_channel_id": None,    # 募集カード送信先チャンネルID
    "event_active": False,         # イベント中かどうか
# ... existing code ...
@bot.tree.command(name="チャンネル設定", description="【管理者】パネル用・ログ用・募集用のチャンネルを設定します")
@app_commands.describe(
    パネル用="お助け掲示板のパネルを置くチャンネル",
    ログ集計用="イベント終了時のランキング等を送信するチャンネル",
    募集用チャンネル="お助け募集カードが自動送信されるチャンネル（省略時は実行した部屋）"
)
async def set_channels(
    interaction: discord.Interaction, 
    パネル用: discord.TextChannel, 
    ログ集計用: discord.TextChannel,
    募集用チャンネル: discord.TextChannel = None
):
    if not await admin_check(interaction):
        return

    db["panel_channel_id"] = パネル用.id
    db["log_channel_id"] = ログ集計用.id
    if 募集用チャンネル:
        db["request_channel_id"] = 募集用チャンネル.id

    req_ch_text = f"\n・お助け募集送信先: {募集用チャンネル.mention}" if 募集用チャンネル else "\n・お助け募集送信先: 未設定（実行した部屋）"
    
    await interaction.response.send_message(
        f"✅ チャンネルを設定しました！\n・パネル設置先: {パネル用.mention}\n・ログ用: {ログ集計用.mention}{req_ch_text}",
        ephemeral=True
    )

@bot.tree.command(name="パネル設置", description="【管理者】お助け募集パネルを設置します")
# ... existing code ...
# 定時タスク: 30分経過後の自動討伐完了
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
