# cogs/rpg_system/ui.py
from __future__ import annotations
import discord
import functools
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from utils.db import rpg_web_tokens_collection

if TYPE_CHECKING:
    from .engine import RPGEngine

# --- STANDARD GAME UI (FALLBACK) ---
class RPGGameView(discord.ui.View):
    def __init__(self, cog, thread_id: int):
        super().__init__(timeout=None) # Persists indefinitely until replaced
        self.cog = cog
        self.thread_id = thread_id

    @discord.ui.button(label="Reroll Turn", style=discord.ButtonStyle.secondary, emoji="🎲", custom_id="rpg_reroll_btn")
    async def reroll_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        # The logic for rerolling is handled back in the main cog.py to keep UI clean
        await self.cog.reroll_turn_callback(interaction, self.thread_id)


# --- DYNAMIC ACTION UI ---
class DynamicActionView(discord.ui.View):
    def __init__(self, engine: RPGEngine, channel: discord.Thread, user: discord.Member, actions: list[str]):
        super().__init__(timeout=300)  # 5 minute timeout for the buttons
        self.engine = engine
        self.channel = channel
        self.user = user
        self.message = None

        # Dynamically create a button for each action proposed by the AI
        for action_text in actions:
            label = action_text if len(action_text) <= 80 else action_text[:77] + "..."
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"rpg_action_{action_text[:30]}")
            
            # Use a partial to "freeze" the action_text for the callback
            button.callback = functools.partial(self.action_callback, action=action_text)
            self.add_item(button)

    async def action_callback(self, interaction: discord.Interaction, action: str):
        if self.user and interaction.user.id != self.user.id:
            return await interaction.response.send_message("⚠️ Only the adventure's player can choose.", ephemeral=True)
        await interaction.response.defer()

        # Disable buttons on the original message to prevent double-clicks
        for item in self.children:
            item.disabled = True
        try:
            await interaction.edit_original_response(view=self)
        except discord.NotFound:
            pass
        
        self.stop()

        # The user's choice is posted as a new message for clarity in the chat log
        await self.channel.send(f"**{interaction.user.display_name}** chose to: *{action}*")

        # Re-construct the prompt and send it to the engine
        prompt = f"{interaction.user.name}: {action}"
        await self.engine.process_turn(
            channel=self.channel,
            prompt=prompt,
            user=interaction.user,
            message_id=None
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.NotFound:
                pass


# --- ADVENTURE SETUP UI ---
class AdventureSetupView(discord.ui.View):
    """Single-player: the person who ran /rpg start sets up and plays the adventure."""
    def __init__(self, bot, owner: discord.Member):
        super().__init__(timeout=600)
        self.bot = bot
        self.owner = owner
        self.message = None

    def embed(self) -> discord.Embed:
        embed = discord.Embed(title="⚔️ New Adventure", color=discord.Color.blue(),
                              description="Set up your story and character on the web, then play it here.")
        embed.set_footer(text="Want the AI to set it up from a description instead? Use /rpg quick.")
        return embed

    @discord.ui.button(label="Start Web Setup", style=discord.ButtonStyle.green, emoji="🌐")
    async def start_web_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner.id:
            return await interaction.response.send_message("⚠️ Only the player who ran this can set it up.", ephemeral=True)
        
        # Generate token and link for the Web Dashboard
        token = str(uuid.uuid4())
        rpg_web_tokens_collection.insert_one({
            "token": token, 
            "user_id": interaction.user.id, 
            "guild_id": interaction.guild_id, 
            "status": "pending", 
            "created_at": datetime.utcnow()
        })
        
        # Hardcoding the URL structure to match your dashboard.py logic
        url = f"http://0.0.0.0:8000/rpg/setup?token={token}"
        
        await interaction.response.send_message(f"Click [here]({url}) to configure the adventure and characters!", ephemeral=True)
        
        # Disable buttons once setup begins
        for item in self.children:
            item.disabled = True
        await interaction.message.edit(view=self)
        self.stop()
