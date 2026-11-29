import discord
import asyncio
import logging
import random
import re
from redbot.core import commands, Config
from redbot.core.bot import Red
from discord.utils import get

log = logging.getLogger("red.reediculous-cogs.verifier")

VERIFY_BUTTON_ID = "verifier:verify"
DEFAULT_PANEL_MESSAGE = (
    "Click Verify to begin the verification process. Only you can see your answers."
)
DEFAULT_PANEL_COLOR = 0x5865F2

class VerifierAnswerModal(discord.ui.Modal):
    """Private popup that collects one verification answer."""

    def __init__(self, cog: "Verifier", question_text: str, question_index: int):
        super().__init__(title="Verification")
        self.cog = cog
        self.question_index = question_index
        question = (question_text or "Answer the verification question.").strip()
        if len(question) > 4000:
            question = question[:3999] + "…"

        text_display = getattr(discord.ui, "TextDisplay", None)
        if text_display is not None:
            self.add_item(text_display(question))
            input_label = "Answer"
        else:
            input_label = question[:45] or "Answer"

        self.answer = discord.ui.TextInput(
            label=input_label,
            placeholder="Type your answer",
            required=True,
            max_length=500,
        )
        self.add_item(self.answer)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.handle_panel_answer(interaction, str(self.answer.value), self.question_index)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        log.error(f"Verification modal error: {error}", exc_info=True)
        message = "There was an error checking your answer. Please contact an admin."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class VerifierPanelView(discord.ui.View):
    """Persistent Verify button attached to a guild's verification panel."""

    def __init__(self, cog: "Verifier"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Verify",
        style=discord.ButtonStyle.primary,
        custom_id=VERIFY_BUTTON_ID,
    )
    async def verify_button(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await self.cog.handle_verify_button(interaction)


class Verifier(commands.Cog):
    """A cog that handles user verification with questions."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=10061998)
        self.panel_view = VerifierPanelView(self)
        self._sessions = {}
        self.forbidden_help_message = (
            'please enable direct messages from server members to complete the verification process.\n'
            'On desktop: click the server name, then "Privacy Settings", and turn on "Direct Messages"\n'
            'On Mobile: click the server name, then scroll down and turn on "Allow Direct Messages"'
        )
        default_guild = {
            "questions": [],
            "role_id": None,
            "kick_on_fail": False,
            "verification_enabled": False,
            "num_questions_to_ask": None,
            "use_dms": True,
            "panel_channel_id": None,
            "panel_message_id": None,
            "panel_message": DEFAULT_PANEL_MESSAGE,
            "panel_color": DEFAULT_PANEL_COLOR,
        }
        self.config.register_guild(**default_guild)

    async def cog_load(self):
        """Listen for verification panel buttons."""
        self.bot.add_view(self.panel_view)

    async def get_prefix(self, member: discord.Member):
        # Retrieve the prefix for the guild
        prefixes = await self.bot.get_prefix(member)
        if isinstance(prefixes, list):
            return prefixes[0]
        return prefixes

    def normalize_answer(self, answer: str):
        # Remove non-alphanumeric characters and convert to lowercase
        return re.sub(r'[^a-zA-Z0-9]', '', answer).lower()

    def select_questions(self, questions, num_questions_to_ask):
        """Choose the questions for one attempt, keeping sticky questions first."""
        sticky_questions = [q for q in questions if q.get("sticky")]
        non_sticky_questions = [q for q in questions if not q.get("sticky")]

        if num_questions_to_ask:
            if len(sticky_questions) > num_questions_to_ask:
                return sticky_questions
            num_additional_questions = num_questions_to_ask - len(sticky_questions)
            if num_additional_questions > len(non_sticky_questions):
                num_additional_questions = len(non_sticky_questions)
            if num_additional_questions > 0:
                return sticky_questions + random.sample(non_sticky_questions, num_additional_questions)
            return sticky_questions
        return list(questions)

    async def uses_dms(self, guild: discord.Guild) -> bool:
        """True when this server sends verification questions in direct messages."""
        return bool(await self.config.guild(guild).use_dms())

    async def _ephemeral(self, interaction: discord.Interaction, content: str = None, **kwargs):
        """Send an ephemeral reply, or a followup if this interaction already responded."""
        payload = dict(kwargs)
        payload["ephemeral"] = True
        if content is not None:
            payload["content"] = content
        if interaction.response.is_done():
            await interaction.followup.send(**payload)
        else:
            await interaction.response.send_message(**payload)

    async def _interaction_member(self, interaction: discord.Interaction):
        """Return the clicking member when the interaction is in a guild."""
        if interaction.guild is None:
            return None
        member = interaction.user
        if isinstance(member, discord.Member):
            return member
        member = interaction.guild.get_member(interaction.user.id)
        if member is not None:
            return member
        try:
            return await interaction.guild.fetch_member(interaction.user.id)
        except (discord.NotFound, discord.HTTPException):
            return None

    async def _notify_dm_blocked(self, channel, member: discord.Member):
        if channel is None:
            return
        try:
            await channel.send(f"{member.mention}, {self.forbidden_help_message}")
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def panel_channel(self, guild: discord.Guild):
        """Return the channel that holds this guild's verification panel, if it still exists."""
        channel_id = await self.config.guild(guild).panel_channel_id()
        if not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def build_panel_embed(self, guild: discord.Guild) -> discord.Embed:
        """Build the public verification panel embed from this server's message and color."""
        message = await self.config.guild(guild).panel_message()
        color = await self.config.guild(guild).panel_color()
        if not message:
            message = DEFAULT_PANEL_MESSAGE
        if color is None:
            color = DEFAULT_PANEL_COLOR
        return discord.Embed(title="Verification", description=str(message)[:4096], color=int(color))

    async def refresh_panel(self, guild: discord.Guild):
        """Edit the posted panel. Clear stored ids if it is gone."""
        channel_id = await self.config.guild(guild).panel_channel_id()
        message_id = await self.config.guild(guild).panel_message_id()
        if not channel_id or not message_id:
            return

        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                await self.config.guild(guild).panel_channel_id.set(None)
                await self.config.guild(guild).panel_message_id.set(None)
                return
            except (discord.Forbidden, discord.HTTPException) as e:
                log.warning(f"Could not refresh verification panel in {guild.name}: {e}")
                return

        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            await self.config.guild(guild).panel_channel_id.set(None)
            await self.config.guild(guild).panel_message_id.set(None)
            return
        except (discord.Forbidden, discord.HTTPException) as e:
            log.warning(f"Could not refresh verification panel in {guild.name}: {e}")
            return

        try:
            await message.edit(embed=await self.build_panel_embed(guild), view=VerifierPanelView(self))
        except (discord.Forbidden, discord.HTTPException) as e:
            log.warning(f"Could not refresh verification panel in {guild.name}: {e}")

    async def ask_questions(self, member: discord.Member, guild: discord.Guild, channel: discord.TextChannel):
        prefix = await self.get_prefix(member)
        config = await self.config.guild(guild).all()
        questions = config['questions']
        role_id = config['role_id']
        role = get(guild.roles, id=role_id)
        kick_on_fail = config['kick_on_fail']
        questions_to_ask = self.select_questions(questions, config['num_questions_to_ask'])

        if not role:
            try:
                await member.send("The admins of this server have enabled verification questions but have not set the role to be granted upon correct answers. Please contact them to have this corrected.")
            except discord.Forbidden:
                await self._notify_dm_blocked(channel, member)
            return

        if not questions_to_ask:
            try:
                await member.send("The admins of this server have enabled verification questions but have not set any questions. Please contact them to have this corrected.")
            except discord.Forbidden:
                await self._notify_dm_blocked(channel, member)
            return

        def check(m):
            return m.author == member and isinstance(m.channel, discord.DMChannel)

        try:
            await member.send("Welcome! Please answer the following questions correctly to gain access to the server. You have 90 seconds to answer each question.")
            for q in questions_to_ask:
                await member.send(q["question"])
                msg = await self.bot.wait_for('message', check=check, timeout=90.0)
                normalized_response = self.normalize_answer(msg.content)
                if not any(normalized_response == self.normalize_answer(answer) for answer in q["answers"]):
                    if kick_on_fail and guild.me and guild.me.guild_permissions.kick_members:
                        await member.send("Incorrect answer. You have been removed from the server.")
                        try:
                            await guild.kick(member)
                        except discord.HTTPException as kick_error:
                            log.warning(f"Could not kick {member} from {guild.name} after a failed verification answer: {kick_error}")
                    else:
                        await member.send("Incorrect answer. Please contact an admin if you believe this is a mistake.")
                    return
            await member.send("Congratulations! You have answered all questions correctly.")
            await member.add_roles(role)
        except discord.Forbidden:
            await self._notify_dm_blocked(channel, member)
        except asyncio.TimeoutError:
            try:
                await member.send(f'You took too long to respond. To restart this process run the command {prefix}verify in the server.')
            except discord.Forbidden:
                await self._notify_dm_blocked(channel, member)

    async def handle_verify_button(self, interaction: discord.Interaction):
        """Open the first question popup, unless this server verifies in direct messages."""
        if interaction.guild is None:
            await self._ephemeral(interaction, "Verification can only be used in a server.")
            return

        member = await self._interaction_member(interaction)
        if member is None:
            await self._ephemeral(interaction, "Could not find you in this server. Please contact an admin.")
            return

        guild = interaction.guild
        verification_enabled = await self.config.guild(guild).verification_enabled()
        if not verification_enabled:
            await self._ephemeral(interaction, "Verification is currently disabled. Please contact an admin.")
            return

        if await self.uses_dms(guild):
            prefix = await self.get_prefix(member)
            await self._ephemeral(
                interaction,
                f"This server verifies in direct messages. Run `{prefix}verify` in the server.",
            )
            return

        config = await self.config.guild(guild).all()
        role = get(guild.roles, id=config["role_id"]) if config["role_id"] else None
        if role is None:
            await self._ephemeral(interaction, "Verification is not configured. Please contact an admin.")
            return
        if role in member.roles:
            await self._ephemeral(interaction, "You are already verified.")
            return

        questions_to_ask = self.select_questions(config["questions"], config["num_questions_to_ask"])
        if not questions_to_ask:
            await self._ephemeral(interaction, "Verification is not configured. Please contact an admin.")
            return

        self._sessions[(guild.id, member.id)] = {"questions": questions_to_ask, "index": 0}
        await interaction.response.send_modal(
            VerifierAnswerModal(self, questions_to_ask[0].get("question") or "Answer", 0)
        )

    async def handle_panel_answer(self, interaction: discord.Interaction, answer: str, question_index: int):
        """Check one panel answer and either ask the next question or grant the role."""
        if interaction.guild is None:
            await self._ephemeral(interaction, "Verification can only be used in a server.")
            return

        member = await self._interaction_member(interaction)
        if member is None:
            await self._ephemeral(interaction, "Could not find you in this server. Please contact an admin.")
            return

        guild = interaction.guild
        session = self._sessions.get((guild.id, member.id))
        if not session or session.get("index") != question_index:
            await self._ephemeral(interaction, "This attempt expired. Click Verify to start again.")
            return

        questions = session["questions"]
        if question_index >= len(questions):
            self._sessions.pop((guild.id, member.id), None)
            await self._ephemeral(interaction, "This attempt expired. Click Verify to start again.")
            return

        current = questions[question_index]
        normalized_response = self.normalize_answer(answer)
        answers = current.get("answers") or []
        if not any(normalized_response == self.normalize_answer(valid) for valid in answers):
            self._sessions.pop((guild.id, member.id), None)
            kick_on_fail = await self.config.guild(guild).kick_on_fail()
            if kick_on_fail and guild.me and guild.me.guild_permissions.kick_members:
                await self._ephemeral(interaction, "Incorrect answer. You have been removed from the server.")
                try:
                    await guild.kick(member, reason="Incorrect verification answer")
                except discord.HTTPException as e:
                    log.warning(f"Could not kick {member} from {guild.name} after a failed verification answer: {e}")
            else:
                await self._ephemeral(
                    interaction,
                    "Incorrect answer. Please contact an admin if you believe this is a mistake.",
                )
            return

        next_index = question_index + 1
        if next_index < len(questions):
            session["index"] = next_index
            await interaction.response.send_modal(
                VerifierAnswerModal(self, questions[next_index].get("question") or "Answer", next_index)
            )
            return

        self._sessions.pop((guild.id, member.id), None)
        role_id = await self.config.guild(guild).role_id()
        role = get(guild.roles, id=role_id) if role_id else None
        if role is None:
            await self._ephemeral(interaction, "Verification is not configured. Please contact an admin.")
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await member.add_roles(role)
        except discord.HTTPException as e:
            log.warning(f"Could not grant the verified role to {member.id} in {guild.name}: {e}")
            await interaction.followup.send(
                "You answered correctly, but I could not grant your role. Please contact an admin.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "Congratulations! You have answered all questions correctly.",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        verification_enabled = await self.config.guild(member.guild).verification_enabled()
        if verification_enabled and await self.uses_dms(member.guild):
            await self.ask_questions(member, member.guild, member.guild.system_channel)

    @commands.guild_only()
    @commands.command()
    async def verify(self, ctx: commands.Context):
        """Manually trigger the verification process."""
        verification_enabled = await self.config.guild(ctx.guild).verification_enabled()
        if not verification_enabled:
            await ctx.send("Verification is currently disabled.")
            return

        member = ctx.author
        role_id = await self.config.guild(ctx.guild).role_id()
        role = get(ctx.guild.roles, id=role_id)

        if role and role in member.roles:
            await ctx.send("You are already verified.")
            return

        if await self.uses_dms(ctx.guild):
            await self.ask_questions(member, ctx.guild, ctx.channel)
            return

        panel_channel = await self.panel_channel(ctx.guild)
        if panel_channel is not None:
            await ctx.send(
                f"{member.mention}, use the verification panel in {panel_channel.mention}.",
                delete_after=30,
            )
        else:
            await ctx.send(
                f"{member.mention}, an admin needs to post the verification panel with `verifyset panel`.",
                delete_after=30,
            )

    @commands.group()
    @commands.admin_or_permissions(administrator=True)
    @commands.guild_only()
    async def verifyset(self, ctx: commands.Context) -> None:
        """Sets verification module settings."""
        return

    @verifyset.command()
    async def verifiedrole(self, ctx: commands.Context, role: discord.Role):
        """Set the role to be granted upon correct answers."""
        await self.config.guild(ctx.guild).role_id.set(role.id)
        await ctx.send(f"The verified role has been set to {role.name}.")

    @verifyset.command()
    async def addquestion(self, ctx: commands.Context, question: str, *answers: str):
        """Add a question to the verification quiz. Provide multiple answers separated by spaces."""
        async with self.config.guild(ctx.guild).questions() as questions:
            questions.append({"question": question, "answers": list(answers), "sticky": False})
        await ctx.send("Question added.")

    @verifyset.command()
    async def removequestion(self, ctx: commands.Context, index: int):
        """Remove a question from the verification quiz by its index."""
        async with self.config.guild(ctx.guild).questions() as questions:
            if 0 < index <= len(questions):
                removed_question = questions.pop(index - 1)
                await ctx.send(f"Removed question: {removed_question['question']}")
            else:
                await ctx.send("Invalid question index.")

    @verifyset.command()
    async def editquestion(self, ctx: commands.Context, index: int, question: str, *answers: str):
        """Edit a question in the verification quiz by its index."""
        async with self.config.guild(ctx.guild).questions() as questions:
            if 0 < index <= len(questions):
                questions[index - 1] = {"question": question, "answers": list(answers), "sticky": questions[index - 1].get("sticky", False)}
                await ctx.send(f"Question {index} has been updated.")
            else:
                await ctx.send("Invalid question index.")

    @verifyset.command()
    async def listquestions(self, ctx: commands.Context):
        """List all verification questions."""
        questions = await self.config.guild(ctx.guild).questions()
        if not questions:
            await ctx.send("No verification questions set.")
            return

        question_list = "\n".join([f'{i+1}. Q: "{q["question"]}" A: {", ".join(q["answers"])} (Sticky: {"Yes" if q.get("sticky") else "No"})' for i, q in enumerate(questions)])
        await ctx.send(f"Verification Questions:\n{question_list}\n\nThis post will be deleted in 60 seconds.", delete_after=60)

    @verifyset.command()
    async def setkickonfail(self, ctx: commands.Context, kick_on_fail: bool):
        """Enable or disable kicking the user on verification failure."""
        await self.config.guild(ctx.guild).kick_on_fail.set(kick_on_fail)
        status = "enabled" if kick_on_fail else "disabled"
        await ctx.send(f"Kicking on verification failure has been {status}.")

    @verifyset.command()
    async def enabled(self, ctx: commands.Context, verification_enabled: bool):
        """Enable or disable the verification process."""
        await self.config.guild(ctx.guild).verification_enabled.set(verification_enabled)
        status = "enabled" if verification_enabled else "disabled"
        await ctx.send(f"Verification has been {status}.")

    @verifyset.command()
    async def numquestions(self, ctx: commands.Context, num_questions: int | bool):
        """Set the number of questions to ask during verification. Use true to ask all questions."""
        if num_questions is True:
          await self.config.guild(ctx.guild).num_questions_to_ask.set(None)
        else:
          await self.config.guild(ctx.guild).num_questions_to_ask.set(num_questions)

        await ctx.send(f"The number of questions to ask during verification has been set to {num_questions}.")

    @verifyset.command()
    async def stickyquestion(self, ctx: commands.Context, index: int, sticky: bool):
        """Set whether a question is sticky or not by its index."""
        async with self.config.guild(ctx.guild).questions() as questions:
            if 0 < index <= len(questions):
                questions[index - 1]["sticky"] = sticky
                status = "sticky" if sticky else "non-sticky"
                await ctx.send(f"Question {index} has been marked as {status}.")
            else:
                await ctx.send("Invalid question index.")

    @verifyset.command()
    async def dms(self, ctx: commands.Context, use_dms: bool):
        """Choose direct messages or the verification panel for this server."""
        await self.config.guild(ctx.guild).use_dms.set(use_dms)
        if use_dms:
            await ctx.send("Verification will be sent in direct messages when a member joins or runs `verify`.")
        else:
            await ctx.send("Verification uses the panel. Post one with `verifyset panel` if you have not already.")

    @verifyset.command()
    async def panel(self, ctx: commands.Context, channel: discord.TextChannel = None):
        """Post the verification panel. Members answer from the button on that message."""
        channel = channel or ctx.channel
        if not isinstance(channel, discord.TextChannel):
            await ctx.send("The verification panel can only be posted in a text channel.")
            return

        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.send_messages or not permissions.embed_links:
            await ctx.send(f"I need Send Messages and Embed Links in {channel.mention} to post the panel.")
            return

        old_channel_id = await self.config.guild(ctx.guild).panel_channel_id()
        old_message_id = await self.config.guild(ctx.guild).panel_message_id()

        try:
            message = await channel.send(
                embed=await self.build_panel_embed(ctx.guild),
                view=VerifierPanelView(self),
            )
        except discord.Forbidden:
            await ctx.send(f"I need Send Messages and Embed Links in {channel.mention} to post the panel.")
            return
        except discord.HTTPException as e:
            await ctx.send(f"Could not post the verification panel: {e}")
            return

        if old_channel_id and old_message_id and old_message_id != message.id:
            old_channel = ctx.guild.get_channel(old_channel_id)
            if old_channel is None:
                try:
                    old_channel = await ctx.guild.fetch_channel(old_channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    old_channel = None
            if old_channel is not None:
                try:
                    old_message = await old_channel.fetch_message(old_message_id)
                    await old_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        await self.config.guild(ctx.guild).panel_channel_id.set(channel.id)
        await self.config.guild(ctx.guild).panel_message_id.set(message.id)
        await ctx.send(f"Verification panel posted in {channel.mention}.")

    @verifyset.command()
    async def panelmessage(self, ctx: commands.Context, *, message: str):
        """Set the verification panel text. Updates the posted panel."""
        message = message.strip()
        if not message:
            await ctx.send("The panel message cannot be empty.")
            return
        if len(message) > 4096:
            await ctx.send("The panel message must be 4096 characters or fewer.")
            return
        await self.config.guild(ctx.guild).panel_message.set(message)
        await self.refresh_panel(ctx.guild)
        await ctx.send("Panel message updated.")

    @verifyset.command()
    async def panelcolor(self, ctx: commands.Context, color: discord.Color):
        """Set the verification panel color. Example: `#5865F2` or `blurple`."""
        await self.config.guild(ctx.guild).panel_color.set(color.value)
        await self.refresh_panel(ctx.guild)
        await ctx.send(f"Panel color set to `#{color.value:06X}`.")

    async def red_delete_data_for_user(self, **kwargs):
        """Nothing to delete."""
        return
