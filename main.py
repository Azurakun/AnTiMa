# main.py
import discord
from discord.ext import commands
import os
import asyncio
import logging
from dotenv import load_dotenv
from utils.db import init_db
import subprocess
import sys

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.reactions = True

class AnTiMaBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=commands.when_mentioned_or("!"),
            intents=intents,
            help_command=None
        )

    async def setup_hook(self):
        initial_extensions = [
            'cogs.configuration_cog',  # Settings
            'cogs.ai_chat.cog',        # AI Chat
            'cogs.rpg_system',         # RPG System (Folder)
            'cogs.stats_cog',          # Dashboard Stats
            'cogs.admin_cog',          # Moderation
            'cogs.scam_guard_cog',     # Hacked-account scam detection
            'cogs.welcome_cog',
            'cogs.reminders_cog',
            'cogs.logging_cog',
            'cogs.reaction_roles_cog',
            'cogs.anime_cog',
            'cogs.ticket_cog'
        ]

        for ext in initial_extensions:
            try:
                await self.load_extension(ext)
                logger.info(f"✅ Loaded extension: {ext}")
            except Exception as e:
                logger.error(f"❌ Failed to load extension {ext}: {e}")

        try:
            synced = await self.tree.sync()
            logger.info(f"Synced {len(synced)} slash commands.")
        except Exception as e:
            logger.error(f"Failed to sync slash commands: {e}")

    async def on_ready(self):
        logger.info(f'Logged in as {self.user} (ID: {self.user.id})')
        logger.info('------')

bot = AnTiMaBot()

async def run_bot():
    # TOKEN is accepted for older .env files.
    token = os.getenv("DISCORD_TOKEN") or os.getenv("TOKEN")
    if not token or token.startswith("YOUR_"):
        sys.exit("❌ DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in.")
    if not os.getenv("DASHBOARD_PASSWORD"):
        logger.warning("DASHBOARD_PASSWORD is not set: the admin dashboard is disabled (web chat/RPG still work).")

    init_db()
    
    print("🌐 Launching Dashboard with Gunicorn...")

    # --- GUNICORN CONFIGURATION ---
    # Railway assigns a PORT env var. We fallback to 8000 for local testing.
    port = os.getenv("PORT", "8000")

    # Command to run Gunicorn
    # -w 1: Single worker process (see below)
    # -k uvicorn.workers.UvicornWorker: Use Uvicorn for FastAPI support
    # --bind 0.0.0.0:PORT: Bind to the external interface and assigned port

    if sys.platform == "win32":
        # Windows does not support Gunicorn (no fcntl). Use Uvicorn directly.
        print(f"🖥️  Running on Windows: Using Uvicorn directly on port {port}")
        gunicorn_cmd = [
            sys.executable, "-m", "uvicorn",
            "dashboard:app",
            "--host", "0.0.0.0",
            "--port", port,
            "--log-level", "info"
        ]
    else:
        # Linux/Cloud (Railway): Use Gunicorn for production
        gunicorn_cmd = [
            "gunicorn", 
            "dashboard:app", 
            "-w", "1",  # One worker: the web RPG engine keeps per-process session state
            "-k", "uvicorn.workers.UvicornWorker", 
            "--bind", f"0.0.0.0:{port}",
            "--access-logfile", "-", 
            "--error-logfile", "-"
        ]
    
    # Start Gunicorn as a subprocess so it runs alongside the bot
    dashboard_process = subprocess.Popen(gunicorn_cmd)
    
    try:
        async with bot:
            await bot.start(token)
    except KeyboardInterrupt:
        pass
    finally:
        print("\n🛑 Shutting down...")
        # Ensure the dashboard process is terminated when the bot stops
        if dashboard_process.poll() is None:
            dashboard_process.terminate()
            try:
                dashboard_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                dashboard_process.kill()

if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        pass