import asyncio
import enum
import logging

import discord
from discord import app_commands
from discord.ext import commands

from tle import constants
from tle.util import codeforces_common as cf_common
from tle.util import discord_common

_STAR = '\N{WHITE MEDIUM STAR}'
_STAR_ORANGE = 0xffaa10
_STAR_THRESHOLD = 5
_CONTEXT_MENU_NAME = 'Add to Starboard'
_MAX_FIELD_LENGTH = 1024  # Discord's limit for an embed field value
_CONTENT_HIDDEN = ('Not visible to the bot. Right-click (or long-press) the original '
                   f'message, then Apps → {_CONTEXT_MENU_NAME} to show its text here.')


class StarboardCogError(commands.CommandError):
    pass


class _Outcome(enum.Enum):
    BELOW_THRESHOLD = enum.auto()
    ALREADY_POSTED = enum.auto()
    ADDED = enum.auto()
    UPDATED = enum.auto()


def _star_count(reactions):
    return sum(reaction.count for reaction in reactions if str(reaction) == _STAR)


def _truncate(text, limit=_MAX_FIELD_LENGTH):
    return text if len(text) <= limit else text[:limit - 1] + '…'


class Starboard(commands.Cog):
    """Repost messages that collect enough stars to a starboard channel.

    Without the Message Content intent, a message the bot fetches itself comes
    back with empty content, attachments and embeds (unless the bot wrote it).
    A message context menu command is the exception: Discord puts the full
    target message into the interaction. So the two triggers split the work:

    - Reaching the star threshold still posts an entry automatically, but one
      fetched over REST, so usually without the text. Such an entry says so and
      names the context menu.
    - "Add to Starboard" on a message with enough stars posts the entry with its
      full content, or fills the content into the entry the stars already made.
    """

    def __init__(self, bot):
        self.bot = bot
        self.locks = {}
        self.logger = logging.getLogger(self.__class__.__name__)
        self.ctx_menu = app_commands.ContextMenu(
            name=_CONTEXT_MENU_NAME,
            callback=self.starboard_context_menu,
        )
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self):
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    @app_commands.guild_only()
    async def starboard_context_menu(self, interaction: discord.Interaction,
                                     message: discord.Message):
        # A context menu is a plain app command, not a hybrid one, so neither
        # the global before_invoke defer nor bot_error_handler covers it: it
        # has to acknowledge the interaction and answer every failure itself.
        await interaction.response.defer(ephemeral=True)
        try:
            embed = await self._star_from_context_menu(interaction, message)
        except StarboardCogError as e:
            embed = discord_common.embed_alert(str(e))
        except discord.Forbidden:
            embed = discord_common.embed_alert(
                "I don't have permission to read that message's channel "
                'or to post in the starboard channel.')
        except discord.NotFound:
            embed = discord_common.embed_alert(
                'That message or the starboard channel no longer exists.')
        except Exception:
            await interaction.followup.send(
                embed=discord_common.embed_alert('Something went wrong while starring this message.'),
                ephemeral=True,
            )
            raise
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _star_from_context_menu(self, interaction, message):
        res = cf_common.user_db.get_starboard(interaction.guild_id)
        if res is None:
            raise StarboardCogError('Starboard is not set up in this server.')
        starboard_channel_id = int(res[0])

        # The interaction's copy of the message has the full content but is
        # not guaranteed to carry reactions, so fetch the message for the count.
        fetched = await message.channel.fetch_message(message.id)
        stars = _star_count(fetched.reactions)
        outcome = await self.check_and_add_to_starboard(
            starboard_channel_id, message, interaction.user.id,
            reactions=fetched.reactions, full_content=True,
        )

        if outcome is _Outcome.ADDED:
            return discord_common.embed_success('Added the message to the starboard.')
        if outcome is _Outcome.UPDATED:
            return discord_common.embed_success(
                'This message was already on the starboard; its entry now shows the full content.')
        return discord_common.embed_alert(
            f'A message needs at least {_STAR_THRESHOLD} {_STAR} reactions to go on the '
            f'starboard. This one has {stars}.')

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if str(payload.emoji) != _STAR or payload.guild_id is None:
            return
        res = cf_common.user_db.get_starboard(payload.guild_id)
        if res is None:
            return
        starboard_channel_id = int(res[0])
        if payload.channel_id == starboard_channel_id:
            # Starring an entry on the starboard must not repost it there.
            return
        if cf_common.user_db.get_starboard_message(payload.message_id) is not None:
            # Already posted. Skip the fetch: a fetched copy has no content to
            # add, and must not overwrite what the context menu filled in.
            return
        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            return
        try:
            message = await channel.fetch_message(payload.message_id)
            # The intent does not hide the bot's own messages, so for those
            # the fetched copy is complete.
            await self.check_and_add_to_starboard(
                starboard_channel_id, message, payload.user_id,
                reactions=message.reactions,
                full_content=message.author.id == self.bot.user.id,
            )
        except StarboardCogError as e:
            self.logger.info(f'Failed to starboard: {e!r}')
        except discord.HTTPException as e:
            self.logger.info(f'Failed to starboard message {payload.message_id}: {e!r}')

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        if payload.guild_id is None:
            return
        res = cf_common.user_db.get_starboard(payload.guild_id)
        if res is None:
            return
        starboard_channel_id = int(res[0])
        if payload.channel_id != starboard_channel_id:
            return
        cf_common.user_db.remove_starboard_message(starboard_msg_id=payload.message_id)
        self.logger.info(f'Removed message {payload.message_id} from starboard')

    @staticmethod
    def prepare_embed(message, full_content):
        """Build a starboard entry.

        full_content says whether message carries its real content. A message
        the bot fetched over REST without the Message Content intent has empty
        content, attachments and embeds, which must not be read as "no text".
        """
        # Adapted from https://github.com/Rapptz/RoboDanny/blob/rewrite/cogs/stars.py
        embed = discord.Embed(color=_STAR_ORANGE, timestamp=message.created_at)
        embed.add_field(name='Channel', value=message.channel.mention)
        embed.add_field(name='Jump to', value=f'[Original]({message.jump_url})')

        if message.content:
            embed.add_field(name='Content', value=_truncate(message.content), inline=False)
        elif not full_content and not message.attachments and not message.embeds:
            embed.add_field(name='Content', value=_CONTENT_HIDDEN, inline=False)

        if message.embeds:
            data = message.embeds[0]
            if data.type == 'image':
                embed.set_image(url=data.url)

        if message.attachments:
            file = message.attachments[0]
            if file.filename.lower().endswith(('png', 'jpeg', 'jpg', 'gif', 'webp')):
                embed.set_image(url=file.url)
            else:
                embed.add_field(name='Attachment',
                                value=_truncate(f'[{file.filename}]({file.url})'), inline=False)

        embed.set_footer(text=str(message.author), icon_url=message.author.avatar)
        return embed

    async def check_and_add_to_starboard(self, starboard_channel_id, message, user_id, *,
                                         reactions, full_content):
        """Post message to the starboard, or refresh its entry.

        Only a full_content call may refresh an existing entry, so a fetched
        copy can never replace the content a context menu put there.
        """
        guild = message.guild
        starboard_channel = guild.get_channel(starboard_channel_id)
        if starboard_channel is None:
            raise StarboardCogError('Starboard channel not found')

        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            raise StarboardCogError('Cannot starboard this message')
        if full_content and not message.content and not message.attachments:
            raise StarboardCogError('Cannot starboard a message without text or attachments')

        lock = self.locks.get(guild.id)
        if lock is None:
            self.locks[guild.id] = lock = asyncio.Lock()

        async with lock:
            entry_id = cf_common.user_db.get_starboard_message(message.id)
            if entry_id is not None:
                if not full_content:
                    return _Outcome.ALREADY_POSTED
                embed = self.prepare_embed(message, full_content)
                try:
                    await starboard_channel.get_partial_message(entry_id).edit(embed=embed)
                except discord.NotFound:
                    # Deleted while the bot was offline, so on_raw_message_delete
                    # never dropped the row. Post a fresh entry instead.
                    cf_common.user_db.remove_starboard_message(original_msg_id=message.id)
                else:
                    self.logger.info(f'Updated starboard entry for message {message.id} '
                                     f'(Triggered by {user_id})')
                    return _Outcome.UPDATED

            if _star_count(reactions) < _STAR_THRESHOLD:
                return _Outcome.BELOW_THRESHOLD
            embed = self.prepare_embed(message, full_content)
            starboard_message = await starboard_channel.send(embed=embed)
            cf_common.user_db.add_starboard_message(message.id, starboard_message.id, guild.id)
            self.logger.info(f'Added message {message.id} to starboard (Triggered by {user_id})')
            return _Outcome.ADDED

    @commands.hybrid_group(brief='Starboard commands',
                           invoke_without_command=True)
    async def starboard(self, ctx):
        """Group for commands involving the starboard."""
        await ctx.send_help(ctx.command)

    @starboard.command(brief='Set starboard to current channel')
    @commands.has_role(constants.TLE_ADMIN)
    async def here(self, ctx):
        """Set the current channel as starboard."""
        res = cf_common.user_db.get_starboard(ctx.guild.id)
        if res is not None:
            raise StarboardCogError('The starboard channel is already set. Use `clear` before '
                                    'attempting to set a different channel as starboard.')
        cf_common.user_db.set_starboard(ctx.guild.id, ctx.channel.id)
        await ctx.send(embed=discord_common.embed_success('Starboard channel set'))

    @starboard.command(brief='Clear starboard settings')
    @commands.has_role(constants.TLE_ADMIN)
    async def clear(self, ctx):
        """Stop tracking starboard messages and remove the currently set starboard channel
        from settings."""
        cf_common.user_db.clear_starboard(ctx.guild.id)
        cf_common.user_db.clear_starboard_messages_for_guild(ctx.guild.id)
        await ctx.send(embed=discord_common.embed_success('Starboard channel cleared'))

    @starboard.command(brief='Remove a message from starboard')
    @commands.has_role(constants.TLE_ADMIN)
    async def remove(self, ctx, original_message_id: str):
        """Remove a particular message from the starboard database."""
        # A str, not an int: a message id overflows Discord's integer option.
        try:
            msg_id = int(original_message_id)
        except ValueError:
            raise StarboardCogError('Invalid message ID.')
        rc = cf_common.user_db.remove_starboard_message(original_msg_id=msg_id)
        if rc:
            await ctx.send(embed=discord_common.embed_success('Successfully removed'))
        else:
            await ctx.send(embed=discord_common.embed_alert('Not found in database'))

    @discord_common.send_error_if(StarboardCogError)
    async def cog_command_error(self, ctx, error):
        pass


async def setup(bot):
    await bot.add_cog(Starboard(bot))
