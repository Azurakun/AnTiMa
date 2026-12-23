# cogs/rpg_system/ui.py
from __future__ import annotations
import discord
import uuid
from datetime import datetime

from utils.db import rpg_web_tokens_collection

# --- STORY REPLY BUTTONS ---
class RerollModal(discord.ui.Modal, title="Reroll this reply"):
    hint = discord.ui.TextInput(
        label="What should change? (optional)", style=discord.TextStyle.paragraph, required=False, max_length=300,
        placeholder='"shorter", "less talk", "he should be scared". Leave empty to just try again.')

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await interaction.client.get_cog("RPGAdventureCog").reroll_turn(interaction, self.hint.value.strip())


class RerollButton(discord.ui.Button):
    def __init__(self, row=None):
        super().__init__(label="Reroll", style=discord.ButtonStyle.secondary, emoji="🎲", custom_id="rpg_reroll_btn", row=row)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(RerollModal())


class StoryButton(discord.ui.Button):
    """A suggested action, or Previous / Next version."""
    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        cog = interaction.client.get_cog("RPGAdventureCog")
        if self.custom_id.startswith("rpg_action_"):
            await cog.choose_action(interaction, self.custom_id)
        else:
            await cog.switch_version(interaction, -1 if self.custom_id == "rpg_prev_btn" else 1)


class StoryView(discord.ui.View):
    """The buttons under a story reply: suggested actions, the versions a reroll left behind, and Reroll.
    They never expire: the buttons hold no data, everything they need is saved with the turn. The cog registers
    one full copy at startup, which answers clicks on messages from before a restart."""
    def __init__(self, actions=(), shown=0, total=1):
        super().__init__(timeout=None)
        for i, text in enumerate(actions[:5]):  # one row holds five
            self.add_item(StoryButton(label=text if len(text) <= 80 else text[:77] + "...", custom_id=f"rpg_action_{i}", row=0))
        if total > 1:
            self.add_item(StoryButton(label="Previous", emoji="◀️", custom_id="rpg_prev_btn", row=1, disabled=shown == 0))
            self.add_item(discord.ui.Button(label=f"{shown + 1}/{total}", custom_id="rpg_version", row=1, disabled=True))
            self.add_item(StoryButton(label="Next", emoji="▶️", custom_id="rpg_next_btn", row=1, disabled=shown == total - 1))
        self.add_item(RerollButton(row=1))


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
