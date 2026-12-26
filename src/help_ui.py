"""Interactive Vietnamese help menu for prefix commands and the music panel.

The menu is requester-bound and expires. Topic copy stays here so the default
English discord.py help command is never shown to users.
"""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import discord
from discord.ext import commands

HELP_VIEW_TIMEOUT = 180.0
DEFAULT_COMMAND_PREFIX = "!tfd "

# command name -> (argument usage, summary). Usage is omitted when empty.
COMMAND_HELP: dict[str, tuple[str, str]] = {
    "help": (
        "[lệnh]",
        "Mở menu trợ giúp này. Thêm tên lệnh để xem chi tiết lệnh đó.",
    ),
    "music": (
        "",
        "Vào kênh thoại của bạn và gửi bảng điều khiển nhạc dùng chung.",
    ),
    "soundboard": (
        "",
        "Vào kênh thoại, gửi bảng nhạc, và mở bảng âm thanh tùy chỉnh.",
    ),
    "record": (
        "",
        "Mở bảng ghi âm. Bấm Bắt đầu để ghi mỗi người một track, cùng nhạc, TTS và soundboard.",
    ),
    "playlist": (
        "[server] [list | show | create | add | save | play | rename | remove | move | delete]",
        "Tạo, sửa, lưu hàng đợi và phát danh sách cá nhân hoặc chung của máy chủ.",
    ),
    "join": (
        "",
        "Vào kênh thoại và bắt đầu đọc chat văn bản của kênh đó bằng TTS.",
    ),
    "leave": (
        "",
        "Dừng nhạc, tắt đọc chat, và rời kênh thoại.",
    ),
    "forceleave": (
        "",
        "Buộc bot rời khi nó kẹt sau khi kênh thoại tạm bị xóa. Cần quyền Quản trị viên.",
    ),
    "nameannounce": (
        "on | off",
        "Bật hoặc tắt đọc tên người gửi trước nội dung tin nhắn TTS. "
        "Cùng một người nhắn liên tiếp thì chỉ đọc tên ở tin đầu.",
    ),
    "play": (
        "<URL hoặc từ khóa>",
        "Vào kênh thoại (nếu chưa) và xếp bài, playlist, hoặc kết quả tìm kiếm.",
    ),
    "next": (
        "<URL hoặc từ khóa>",
        "Thêm bài hoặc playlist vào hàng đợi mà không cắt bài đang phát.",
    ),
    "pause": (
        "",
        "Tạm dừng bài đang phát.",
    ),
    "resume": (
        "",
        "Tiếp tục bài đang tạm dừng.",
    ),
    "jump": (
        "HH:MM:SS",
        "Tua bài hiện tại đến mốc thời gian. Ví dụ: 00:01:30.",
    ),
    "skip": (
        "",
        "Bỏ phiếu bỏ qua bài đang phát; đủ nửa phòng thì cắt.",
    ),
    "loop": (
        "",
        "Chuyển lặp: tắt → bài hiện tại → cả hàng đợi.",
    ),
    "stop": (
        "",
        "Dừng bài hiện tại và xóa hàng đợi. Bot ở lại kênh; phiên đọc chat không bị tắt.",
    ),
    "search": (
        "<từ khóa>",
        "Hiện tối đa năm kết quả YouTube (không tự xếp hàng).",
    ),
}


@dataclass(frozen=True, slots=True)
class HelpTopic:
    key: str
    label: str
    emoji: str
    description: str


HELP_TOPICS: tuple[HelpTopic, ...] = (
    HelpTopic("overview", "Bắt đầu", "📘", "Cách mở bảng điều khiển"),
    HelpTopic("panel", "Bảng điều khiển", "🎛️", "Các nút trên bảng nhạc"),
    HelpTopic("commands", "Lệnh chữ", "⌨️", "Các lệnh với tiền tố bot"),
    HelpTopic("tts", "Đọc tin nhắn", "💬", "TTS trong kênh thoại"),
    HelpTopic("settings", "Cài đặt âm thanh", "⚙️", "Âm lượng, TTS, và đọc tên"),
)

HELP_TOPIC_KEYS: tuple[str, ...] = tuple(topic.key for topic in HELP_TOPICS)


def normalize_help_prefix(prefix: object) -> str:
    """Return a usable command prefix, falling back to the application default."""
    if isinstance(prefix, str) and prefix:
        return prefix
    return DEFAULT_COMMAND_PREFIX


def _command(prefix: str, name: str, usage: str = "") -> str:
    extra = f" {usage}" if usage else ""
    return f"`{prefix}{name}{extra}`"


def build_help_embed(page: str, prefix: str) -> discord.Embed:
    """Render one help topic. Unknown keys fall back to the overview page."""
    prefix = normalize_help_prefix(prefix)
    builder = _PAGE_BUILDERS.get(page, _build_overview)
    return builder(prefix)


def build_command_help_embed(name: str, prefix: str) -> discord.Embed | None:
    """Render a single command page, or ``None`` when the name is unknown."""
    prefix = normalize_help_prefix(prefix)
    entry = COMMAND_HELP.get(name)
    if entry is None:
        return None
    usage, summary = entry
    embed = discord.Embed(
        title=f"Lệnh {_command(prefix, name, usage)}",
        description=summary,
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Cách dùng",
        value=_command(prefix, name, usage),
        inline=False,
    )
    extra = _COMMAND_DETAILS.get(name)
    if extra:
        embed.add_field(name="Chi tiết", value=extra, inline=False)
    embed.set_footer(text="Chọn một chủ đề bên dưới để xem menu đầy đủ.")
    return embed


def _base_embed(title: str, description: str) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.blurple(),
    )
    embed.set_footer(text="Chỉ người mở menu này mới chọn được chủ đề. Hết hạn sau 3 phút.")
    return embed


def _build_overview(prefix: str) -> discord.Embed:
    music = _command(prefix, "music")
    help_cmd = _command(prefix, "help", "[lệnh]")
    return _base_embed(
        "Trợ giúp TFD Voice",
        "Bot nhạc và đọc chat trong kênh thoại.\n\n"
        "**Bắt đầu nhanh**\n"
        f"1. Vào một kênh thoại.\n"
        f"2. Dùng {music} hoặc `/music` để mở **bảng điều khiển nhạc**.\n"
        "3. Bấm **Tìm bài** để tìm bài, dán URL YouTube/Spotify, hoặc playlist.\n\n"
        "Chỉ thành viên trong **đúng kênh thoại** của bot mới dùng được nút "
        "và lệnh điều khiển — kể cả quản trị viên cũng phải vào cùng phòng.\n\n"
        f"Chọn chủ đề bên dưới, hoặc dùng {help_cmd} để xem một lệnh cụ thể.",
    )


def _build_panel(prefix: str) -> discord.Embed:
    embed = _base_embed(
        "Bảng điều khiển nhạc",
        f"Mở bảng bằng {_command(prefix, 'music')} khi bạn đang trong kênh thoại. "
        "Mọi thành viên trong phòng đó dùng chung một bảng. "
        "Tìm kiếm, hàng đợi đầy đủ, xác nhận xóa, và lỗi chỉ hiện với người bấm.",
    )
    embed.add_field(
        name="Thêm và phát",
        value=(
            "**Tìm bài** — tên bài, URL YouTube hoặc Spotify, playlist YouTube/Spotify. "
            "Tìm kiếm hiện tối đa 5 kết quả riêng; playlist thêm tối đa 25 bài mỗi lần.\n"
            "**Tạm dừng / Tiếp tục** — dừng hoặc phát tiếp bài hiện tại.\n"
            "**Trước** — phát lại bài vừa xong; bài hiện tại được đưa lên đầu hàng đợi.\n"
            "**Bài tiếp** — bỏ phiếu bỏ qua bài đang phát (đủ nửa phòng thì cắt).\n"
            "**Lặp** — tắt → lặp bài → lặp cả hàng đợi.\n"
            "**Tua đến** — nhảy tới mốc `HH:MM:SS`."
        ),
        inline=False,
    )
    embed.add_field(
        name="Hàng đợi",
        value=(
            "**Hàng đợi** — danh sách chờ, 10 bài mỗi trang; xáo trộn, xóa một bài, đổi chỗ.\n"
            "**Xóa hàng đợi** — xóa bài đang chờ; bài hiện tại vẫn phát. Có bước xác nhận.\n"
            "**Dừng** — dừng bài hiện tại và xóa hàng đợi. Bot ở lại kênh; "
            "phiên đọc chat không bị tắt."
        ),
        inline=False,
    )
    embed.add_field(
        name="Danh sách phát",
        value=(
            "**Danh sách phát** mở thư viện riêng của bạn. Bấm **Máy chủ** để "
            "xem danh sách chung. Tạo, đổi tên, xóa danh sách chung hoặc lưu hàng đợi "
            "vào thư viện chung cần quyền Quản lý máy chủ. "
            "**Phát** thêm vào cuối hàng đợi. Danh sách vẫn còn sau khi bot khởi động lại."
        ),
        inline=False,
    )
    embed.add_field(
        name="Giọng nói và phòng",
        value=(
            "**Đọc tên bài** — đọc to tiêu đề khi bài mới bắt đầu. "
            "Dòng chữ **Đang phát** vẫn được gửi khi tắt đọc.\n"
            "**Đọc tin nhắn** — đọc chat văn bản của kênh thoại.\n"
            "**Bảng âm thanh** — thêm URL hoặc tìm MyInstants, phát clip đè lên nhạc.\n"
            "**Cài đặt âm thanh** — bật hoặc tắt đọc tên bài hát, đọc tin nhắn, "
            "đọc tên người gửi, và thông báo tham gia, rời đi, tắt âm, tắt mic. "
            "Nút **Âm lượng** trong đó mở form âm lượng, ngôn ngữ TTS, và đưa bảng lên.\n"
            "**Rời** — dừng nhạc, tắt đọc chat, và rời kênh thoại.\n"
            "**Trợ giúp** — menu này, không cần ở trong kênh thoại."
        ),
        inline=False,
    )
    return embed


def _command_lines(prefix: str, names: tuple[str, ...]) -> str:
    lines = []
    for name in names:
        usage, summary = COMMAND_HELP[name]
        lines.append(f"{_command(prefix, name, usage)} — {summary}")
    return "\n".join(lines)


def _build_commands(prefix: str) -> discord.Embed:
    embed = _base_embed(
        "Lệnh chữ",
        f"Tiền tố hiện tại gồm khoảng trắng cuối nếu có. Ví dụ: {_command(prefix, 'music')}.",
    )
    embed.add_field(
        name="Nhạc",
        value=_command_lines(
            prefix,
            (
                "music",
                "play",
                "next",
                "pause",
                "resume",
                "jump",
                "skip",
                "loop",
                "stop",
                "search",
            ),
        ),
        inline=False,
    )
    embed.add_field(
        name="Thoại và TTS",
        value=_command_lines(
            prefix,
            ("join", "leave", "forceleave", "nameannounce", "soundboard", "record"),
        ),
        inline=False,
    )
    embed.add_field(
        name="Menu trợ giúp",
        value=(
            f"{_command(prefix, 'help')} mở menu này. "
            f"{_command(prefix, 'help', COMMAND_HELP['help'][0])} xem một lệnh."
        ),
        inline=False,
    )
    embed.add_field(
        name="Danh sách phát",
        value=_command_lines(prefix, ("playlist",)),
        inline=False,
    )
    return embed


def _build_tts(prefix: str) -> discord.Embed:
    embed = _base_embed(
        "Đọc tin nhắn (TTS)",
        "Bot có thể đọc chat văn bản của kênh thoại và đọc tiêu đề bài hát. "
        "Cần `TTS_ENABLED=true` (mặc định).",
    )
    embed.add_field(
        name="Bắt đầu và dừng",
        value=(
            f"{_command(prefix, 'join')} hoặc nút **Đọc tin nhắn** trên bảng — "
            "bắt đầu đọc chat kênh thoại, không dừng nhạc.\n"
            f"{_command(prefix, 'leave')} hoặc nút **Rời** — tắt đọc chat, dừng nhạc, và rời phòng.\n"
            f"{_command(prefix, 'forceleave')} — quản trị viên buộc bot thoát khi nó kẹt trong kênh thoại đã bị xóa.\n"
            f"{_command(prefix, 'stop')} hoặc nút **Dừng** — chỉ dừng nhạc; phiên đọc chat vẫn chạy."
        ),
        inline=False,
    )
    embed.add_field(
        name="Cách đọc",
        value=(
            "Mặc định chỉ đọc nội dung tin nhắn. "
            "Bật **Đọc tên người gửi** trong **Cài đặt âm thanh**, hoặc "
            f"{_command(prefix, 'nameannounce', 'on')}, để đọc `Tên nói …` "
            "khi đổi người gửi. Tin nhắn liên tiếp của cùng một người chỉ đọc "
            f"nội dung. {_command(prefix, 'nameannounce', 'off')} tắt tên.\n"
            "Lệnh bot (tin bắt đầu bằng tiền tố) không được đọc. "
            "**Thông báo người tham gia** (mặc định bật) đọc `Tên đã tham gia`. "
            "**Thông báo người rời đi**, **Thông báo tắt âm**, và **Thông báo tắt mic** "
            "mặc định tắt. Tự tắt mic đọc `Tên đã tắt mic` hoặc `Tên đã bật mic`. "
            "Server mute đọc `Tên đã bị nhét giẻ vào mồm`. "
            "Tự tắt âm đọc `Tên đã tắt âm` hoặc `Tên đã bật âm`. "
            "Server deafen đọc `Tên đã bị đấm thủng lỗ tai`. "
            "Âm và mic cùng nguồn đổi cùng lúc thì chỉ đọc câu âm.\n"
            "Khi nhạc đang phát, bot giảm âm lượng nhạc, đọc tin, rồi khôi phục."
        ),
        inline=False,
    )
    embed.add_field(
        name="Đọc tên bài",
        value=(
            "Nút **Đọc tên bài** trên bảng, hoặc **Đọc tên bài hát** trong "
            "**Cài đặt âm thanh**, bật hoặc tắt đọc tiêu đề khi bài mới bắt đầu. "
            "Tắt đọc thì dòng chữ **Đang phát** vẫn được gửi. "
            "Các nút đọc mờ khi TTS bị tắt trên bot."
        ),
        inline=False,
    )
    return embed


def _build_settings(prefix: str) -> discord.Embed:
    embed = _base_embed(
        "Cài đặt âm thanh",
        "Nút **Cài đặt âm thanh** trên bảng mở các nút bật/tắt. "
        "Thông số dùng chung cho cả máy chủ, không theo từng người. "
        "Mất khi bot khởi động lại.",
    )
    embed.add_field(
        name="Các nút",
        value=(
            "**Đọc tên bài hát** — đọc tiêu đề khi bài mới bắt đầu. Mặc định bật khi TTS bật.\n"
            "**Đọc tin nhắn** — đọc chat của kênh thoại. Mặc định tắt.\n"
            "**Đọc tên người gửi** — đọc `Tên nói …` khi đổi người gửi. "
            "Tin liên tiếp của cùng một người chỉ đọc nội dung. Mặc định `off`. "
            f"Lệnh {_command(prefix, 'nameannounce', 'on')} cũng dùng `on` hoặc `off`.\n"
            "**Thông báo người tham gia** — đọc `Tên đã tham gia`. Mặc định bật.\n"
            "**Thông báo người rời đi** — đọc `Tên đã rời đi`. Mặc định tắt.\n"
            "**Thông báo tắt âm** — tự tắt đọc `Tên đã tắt âm` hoặc `Tên đã bật âm`. "
            "Server đọc `Tên đã bị đấm thủng lỗ tai`. Mic cùng nguồn cùng lúc thì chỉ đọc câu âm. "
            "Mặc định tắt.\n"
            "**Thông báo tắt mic** — tự tắt đọc `Tên đã tắt mic` hoặc `Tên đã bật mic`. "
            "Server đọc `Tên đã bị nhét giẻ vào mồm`. Gỡ server mute hoặc server deafen thì im. "
            "Mặc định tắt.\n"
            "**Âm lượng** — form âm lượng nhạc `0`–`200`, mức nhạc khi TTS `0`–`100`, "
            "ngôn ngữ TTS (`vi`, `en`, `ja`, `ko`), và đưa bảng lên (`0` hoặc `1`–`1440`)."
        ),
        inline=False,
    )
    embed.add_field(
        name="Khi nào có hiệu lực",
        value=(
            "Âm lượng nhạc và mức giảm khi TTS áp ngay cho bài đang phát. "
            "Đổi ngôn ngữ dùng cho tin TTS tiếp theo; đoạn đang đọc có thể giữ ngôn ngữ cũ. "
            "Nút đọc tên người gửi áp dụng cho phiên chat đang chạy.\n"
            "Khi TTS tắt trên bot, các nút đọc mờ. Form **Âm lượng** còn âm lượng nhạc "
            "và đưa bảng lên; các mục TTS không đổi."
        ),
        inline=False,
    )
    embed.add_field(
        name="Lệnh liên quan",
        value=f"{_command(prefix, 'music')} mở bảng để vào **Cài đặt âm thanh**.",
        inline=False,
    )
    return embed


_PAGE_BUILDERS = {
    "overview": _build_overview,
    "panel": _build_panel,
    "commands": _build_commands,
    "tts": _build_tts,
    "settings": _build_settings,
}

_COMMAND_DETAILS: dict[str, str] = {
    "record": (
        "Dùng `/record` để mở bảng ghi âm. Bot chỉ bắt đầu ghi khi một người "
        "trong kênh thoại bấm **Bắt đầu**. Hãy báo cho mọi người trước khi ghi.\n"
        "Bấm **Dừng** để lưu. Bot gửi `take.zip` vào kênh văn bản nơi bạn "
        "bắt đầu ghi. Mở lại bảng ở kênh khác không đổi nơi nhận bản ghi."
    ),
    "playlist": (
        "Dùng `/playlist` để mở ngay thư viện riêng.\n"
        '`playlist create "Nhạc tối"` — tạo danh sách.\n'
        '`playlist add "Nhạc tối" <URL hoặc từ khóa>` — thêm bài; '
        "từ khóa lấy kết quả đầu tiên, nút **Thêm bài** cho chọn 5 kết quả.\n"
        '`playlist save "Nhạc tối"` — tạo danh sách từ bài hiện tại và hàng đợi.\n'
        '`playlist play "Nhạc tối"` — thêm toàn bộ vào cuối hàng đợi.\n'
        '`playlist show "Nhạc tối"` — xem các bài.\n'
        '`playlist rename "Nhạc tối" "Nhạc mới"` — đổi tên.\n'
        '`playlist remove "Nhạc tối" 2` — xóa bài số 2.\n'
        '`playlist move "Nhạc tối" 3 1` — chuyển bài 3 lên vị trí 1.\n'
        '`playlist delete "Nhạc tối"` — xóa danh sách.\n'
        '`playlist server list` — danh sách chung của máy chủ; '
        "tạo, đổi tên, xóa hoặc lưu hàng đợi cần quyền Quản lý máy chủ.\n"
        "Thêm tiền tố bot trước các ví dụ. Vào cùng phòng với bot để phát hoặc "
        "lưu hàng đợi. Mỗi lần nhập URL playlist ngoài xét tối đa 25 bài."
    ),
    "music": (
        "Dùng `/music` để nhận liên kết riêng đến bảng chung. Mở bảng mới sẽ tắt bảng cũ. "
        "Sau khi bot khởi động lại, bảng và hàng đợi được khôi phục nếu còn người "
        "trong phòng thoại."
    ),
    "soundboard": (
        "Dùng `/soundboard` để mở thư viện âm thanh của máy chủ. "
        "Chọn âm thanh để phát cùng nhạc. Bấm **Xóa** để chọn riêng âm thanh "
        "muốn xóa trên trang hiện tại mà không cần phát thử. "
        "Dán URL MyInstants, YouTube, tệp âm thanh, hoặc từ khóa MyInstants. "
        "Không dùng được playlist."
    ),
    "join": (
        "Gõ tin trong **chat của kênh thoại** để bot đọc. "
        "Bot ở lại phòng ngay cả khi hàng đợi nhạc trống. "
        "Khi TTS bị tắt, dùng `/music` để nghe nhạc."
    ),
    "leave": "Đây là cách tắt hết nhạc, TTS, và kết nối thoại.",
    "forceleave": (
        "Chỉ quản trị viên. Dùng khi bot kẹt lại sau khi kênh thoại tạm thời "
        "đã bị xóa. Bot đang ở phòng còn hoạt động thì vào phòng đó và dùng leave."
    ),
    "nameannounce": (
        "Chỉ dùng khi phiên đọc chat đang chạy. Giá trị được lưu cho máy chủ "
        "(đến khi bot khởi động lại) và dùng cho phiên sau. "
        "Cùng một người nhắn liên tiếp thì chỉ đọc tên ở tin đầu. "
        "Cũng có trong form **Cài đặt** trên bảng. Mặc định là tắt."
    ),
    "play": (
        "Chấp nhận URL YouTube, URL Spotify (bài, album, playlist), hoặc từ khóa tìm kiếm. "
        "Nếu bot đang ở kênh khác, hãy vào đúng kênh đó thay vì chuyển bot."
    ),
    "next": "Giống play nhưng luôn thêm vào hàng đợi, không cắt bài hiện tại.",
    "jump": "Bài phải đang phát hoặc tạm dừng. Mốc ngoài độ dài bài sẽ bị từ chối.",
    "stop": (
        "Không rời kênh thoại. Nếu phiên đọc chat đang chạy, bot vẫn đọc tin nhắn."
    ),
    "skip": (
        "Mỗi người trong phòng thoại bỏ một phiếu. Đủ nửa số người thật thì cắt bài. "
        "Bấm lại khi đã bỏ phiếu chỉ hiện số phiếu hiện tại."
    ),
    "loop": "Tắt → lặp bài hiện tại → lặp cả hàng đợi → tắt.",
    "search": "Kết quả là liên kết. Dùng play, next, hoặc **Tìm bài** để xếp hàng.",
}


async def _send_ephemeral(interaction: discord.Interaction, content: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True)
        return
    await interaction.response.send_message(content, ephemeral=True)


def _disable(view: discord.ui.View) -> None:
    for child in view.children:
        if hasattr(child, "disabled"):
            child.disabled = True


class HelpTopicSelect(discord.ui.Select["HelpMenuView"]):
    """Single-choice topic selector for the help menu."""

    def __init__(self, current: str) -> None:
        options = [
            discord.SelectOption(
                label=topic.label,
                value=topic.key,
                description=topic.description,
                emoji=topic.emoji,
                default=topic.key == current,
            )
            for topic in HELP_TOPICS
        ]
        super().__init__(
            placeholder="Chọn chủ đề trợ giúp",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="tfd_help_topic",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, HelpMenuView):
            await _send_ephemeral(interaction, "Menu trợ giúp đã hết hạn.")
            return
        try:
            page = self.values[0]
        except IndexError:
            await _send_ephemeral(interaction, "Chủ đề không còn hợp lệ.")
            return
        if page not in HELP_TOPIC_KEYS:
            await _send_ephemeral(interaction, "Chủ đề không còn hợp lệ.")
            return
        view.set_page(page)
        await interaction.response.edit_message(embed=view.render_embed(), view=view)


class HelpMenuView(discord.ui.View):
    """Requester-only topic menu used by ``!tfd help`` and the panel Help button."""

    def __init__(
        self,
        requester_id: int,
        prefix: str,
        *,
        page: str = "overview",
        timeout: float = HELP_VIEW_TIMEOUT,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.prefix = normalize_help_prefix(prefix)
        self.page = page if page in HELP_TOPIC_KEYS else "overview"
        self.message: object | None = None
        self.add_item(HelpTopicSelect(self.page))

    def render_embed(self) -> discord.Embed:
        return build_help_embed(self.page, self.prefix)

    def set_page(self, page: str) -> None:
        self.page = page if page in HELP_TOPIC_KEYS else "overview"
        for child in self.children:
            if isinstance(child, HelpTopicSelect):
                for option in child.options:
                    option.default = option.value == self.page

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.requester_id:
            return True
        await _send_ephemeral(
            interaction,
            "Chỉ người mở menu này mới có thể chọn chủ đề.",
        )
        return False

    async def on_timeout(self) -> None:
        _disable(self)
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException, AttributeError):
                await self.message.edit(view=self)


class InteractiveHelpCommand(commands.HelpCommand):
    """Replace the default English help dump with the interactive topic menu."""

    def __init__(self) -> None:
        super().__init__(
            command_attrs={
                "name": "help",
                "help": "Hiện menu trợ giúp tương tác.",
                "brief": "Hiện menu trợ giúp.",
            },
            verify_checks=False,
        )

    def command_not_found(self, string: str, /) -> str:
        prefix = normalize_help_prefix(self.context.prefix)
        return (
            f"Không tìm thấy lệnh `{string}`. "
            f"Dùng `{prefix}help` hoặc chọn một chủ đề bên dưới."
        )

    def subcommand_not_found(
        self,
        command: commands.Command[Any, Any, Any],
        string: str,
        /,
    ) -> str:
        prefix = normalize_help_prefix(self.context.prefix)
        return (
            f"Lệnh `{command.qualified_name}` không có lệnh con `{string}`. "
            f"Dùng `{prefix}help` để mở menu trợ giúp."
        )

    async def send_bot_help(
        self,
        mapping: Mapping[commands.Cog | None, list[commands.Command[Any, Any, Any]]],
    ) -> None:
        await self._send_menu()

    async def send_cog_help(self, cog: commands.Cog, /) -> None:
        await self._send_menu(page="commands")

    async def send_group_help(self, group: commands.Group[Any, Any, Any], /) -> None:
        await self.send_command_help(group)

    async def send_command_help(self, command: commands.Command[Any, Any, Any], /) -> None:
        prefix = normalize_help_prefix(self.context.prefix)
        embed = build_command_help_embed(command.name, prefix)
        if embed is None:
            await self._send_menu(page="commands")
            return
        await self._send_menu(embed=embed)

    async def send_error_message(self, error: str, /) -> None:
        await self._send_menu(content=error)

    async def _send_menu(
        self,
        *,
        page: str = "overview",
        content: str | None = None,
        embed: discord.Embed | None = None,
    ) -> None:
        prefix = normalize_help_prefix(self.context.prefix)
        view = HelpMenuView(self.context.author.id, prefix, page=page)
        destination = self.get_destination()
        kwargs: dict[str, Any] = {
            "embed": embed or view.render_embed(),
            "view": view,
        }
        message = (
            await destination.send(content, **kwargs)
            if content
            else await destination.send(**kwargs)
        )
        view.message = message
