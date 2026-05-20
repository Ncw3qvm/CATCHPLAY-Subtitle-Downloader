#!/usr/bin/env python3
# coding: utf-8

import argparse
from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
import time
import re
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import pysubs2
import requests
from requests.exceptions import ProxyError, RequestException

from tools.pyshaka.main import CmdArgs, parse as pyshaka_parse
from tools.pyshaka.log import log as pyshaka_log

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)

BASE_DIR = Path(__file__).resolve().parent
AUTH_URL = "https://www.catchplay.com/api/v2/oauth"
PLAY_URL = "https://hp2-api.catchplay.com/me/play"
MEDIA_INFO_URL = "https://vcmsapi.catchplay.com/video/v3/mediaInfo/{video_id}"
DEFAULT_COOKIE_PATH = BASE_DIR / "cookies" / "www.catchplay.com_cookies.txt"
NS = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}


def fail(message: str, exit_code: int = 1) -> None:
    print(f"[-] {message}", file=sys.stderr)
    raise SystemExit(exit_code)


def info(message: str) -> None:
    print(f"[+] {message}")


def debug(enabled: bool, message: str) -> None:
    if enabled:
        print(f"[DEBUG] {message}")


def sanitize_name(name: str) -> str:
    name = html.unescape(name).strip()
    name = re.sub(r'[\\/:*?"<>|]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.rstrip(". ")


def format_output_title(name: str) -> str:
    name = sanitize_name(name)
    if re.search(r'[A-Za-z]', name):
        name = re.sub(r"\s+", ".", name)
        name = re.sub(r"\.+", ".", name).strip(".")
    return name


def join_display_title(local_title: str | None, eng_title: str | None) -> str:
    local_title = (local_title or "").strip()
    eng_title = (eng_title or "").strip()
    if local_title and eng_title and local_title != eng_title:
        return f"{local_title} {eng_title}"
    return local_title or eng_title


def get_language_code(lang: str) -> str:
    mapping = {
        "en": "en",
        "zh-tw": "zh-Hant",
        "zh-hant": "zh-Hant",
        "zh-cn": "zh-Hans",
        "zh-hans": "zh-Hans",
        "ja": "ja",
        "ko": "ko",
        "th": "th",
        "id": "id",
        "ms": "ms",
        "vi": "vi",
        "es": "es",
        "fr": "fr",
        "de": "de",
    }
    normalized = lang.strip().replace("_", "-").lower()
    return mapping.get(normalized, lang)


def build_language_aliases(lang: str) -> set[str]:
    normalized = lang.strip().replace("_", "-")
    aliases = {normalized, normalized.lower()}
    canonical = get_language_code(lang)
    aliases.update(
        {
            canonical,
            canonical.lower(),
            canonical.replace("_", "-"),
            canonical.replace("_", "-").lower(),
        }
    )
    return {alias for alias in aliases if alias}


def parse_number_selection(value: str | None, label: str) -> set[int]:
    if not value:
        return set()

    numbers: set[int] = set()
    for chunk in value.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            start_text, end_text = chunk.split("-", 1)
            if not start_text.strip() or not end_text.strip():
                fail(f"{label} 参数格式无效: {value}")
            start = int(start_text)
            end = int(end_text)
            if end < start:
                start, end = end, start
            numbers.update(range(start, end + 1))
        else:
            numbers.add(int(chunk))
    return numbers


def parse_episode_selection(value: str | None) -> set[int]:
    return parse_number_selection(value, "episode")


def parse_season_selection(value: str | None) -> set[int]:
    return parse_number_selection(value, "season")


def load_connect_sid(cookie_value: str | None, cookie_file: Path | None) -> str:
    if cookie_value:
        return cookie_value.strip()

    env_value = os.environ.get("CATCHPLAY_CONNECT_SID", "").strip()
    if env_value:
        return env_value

    candidate_paths: list[Path] = []
    if cookie_file:
        candidate_paths.append(cookie_file)
    candidate_paths.append(DEFAULT_COOKIE_PATH)

    for path in candidate_paths:
        if not path or not path.is_file():
            continue
        jar = MozillaCookieJar(str(path))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except Exception as exc:
            fail(f"读取 cookies 文件失败: {path} ({exc})")

        for cookie in jar:
            if cookie.name == "connect.sid" and "catchplay.com" in cookie.domain:
                return cookie.value

    fail(
        "没有找到可用的 connect.sid。请用以下任一方式提供：\n"
        "1. --cookie 直接传入\n"
        "2. --cookie-file 指向 cookies.txt\n"
        "3. 设置环境变量 CATCHPLAY_CONNECT_SID\n"
        f"4. 使用默认文件 {DEFAULT_COOKIE_PATH}"
    )
    return ""


@dataclass
class Episode:
    season_number: int
    episode_number: int
    episode_id: str
    series_title: str
    episode_title_local: str

    @property
    def file_stem(self) -> str:
        title = format_output_title(self.series_title)
        return f"{title}.S{self.season_number:02d}E{self.episode_number:02d}"


@dataclass
class MovieInfo:
    movie_id: str
    title: str
    display_title: str
    release_year: str

    @property
    def file_stem(self) -> str:
        title = format_output_title(self.title)
        if self.release_year:
            return f"{title}.{self.release_year}"
        return title


@dataclass
class TextTrack:
    language: str
    init_url: str
    media_pattern: str
    start_number: int
    timescale: int
    segment_numbers: list[int]


@dataclass
class SeasonInfo:
    season_number: int
    season_id: str
    season_url: str
    series_title: str
    display_title: str
    episode_count: int


class CatchplaySubtitleDownloader:
    def __init__(
        self,
        url: str,
        output_dir: Path,
        cookie_value: str | None = None,
        cookie_file: Path | None = None,
        languages: Iterable[str] | None = None,
        season_filter: set[int] | None = None,
        episode_filter: set[int] | None = None,
        segment_workers: int = 32,
        debug_enabled: bool = False,
    ) -> None:
        self.url = url.strip()
        self.output_dir = output_dir
        self.cookie_value = load_connect_sid(cookie_value, cookie_file)
        self.languages = {lang.strip() for lang in (languages or []) if lang.strip()}
        self.season_filter = season_filter or set()
        self.episode_filter = episode_filter or set()
        self.segment_workers = max(1, segment_workers)
        self.debug_enabled = debug_enabled
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.session.cookies.set("connect.sid", self.cookie_value, domain="www.catchplay.com")
        self.region, self.program_id = self.parse_url(self.url)
        self.access_token = ""
        self._segment_thread_local = threading.local()
        pyshaka_log.disabled = not self.debug_enabled

    @staticmethod
    def parse_url(url: str) -> tuple[str, str]:
        match = re.search(r"catchplay\.com/([^/]+)/video/([a-f0-9\-]+)", url, flags=re.I)
        if not match:
            fail("URL 无效，示例: https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f")
        region = match.group(1)
        program_id = match.group(2)
        return region, program_id

    def get_access_token(self) -> str:
        if self.access_token:
            return self.access_token

        response = self.session.get(AUTH_URL, timeout=15)
        self.ensure_ok(response, "获取 oauth token 失败")
        data = self.safe_json(response, "oauth 响应不是有效 JSON")
        token = data.get("access_token")
        if not token:
            fail("oauth 响应里没有 access_token，cookie 很可能已失效")
        self.access_token = token
        return token

    def fetch_page_data(self, url: str | None = None) -> dict:
        target_url = url or self.url
        response = self.session.get(target_url, timeout=20)
        self.ensure_ok(response, "打开 CATCHPLAY 页面失败")
        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>',
            response.text,
        )
        if not match:
            fail("页面里没有找到 __NEXT_DATA__，页面结构可能已变更")
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            fail(f"解析 __NEXT_DATA__ 失败: {exc}")
        return {}

    def get_available_seasons(self) -> list[SeasonInfo]:
        page_data = self.fetch_page_data()
        apollo = page_data["props"]["apolloState"]
        program_key = f"Program:{self.program_id}"
        if program_key not in apollo:
            fail(f"页面数据中找不到 {program_key}")

        program = apollo[program_key]
        program_type = program.get("type")
        if program_type != "SEASON":
            fail(f"当前 URL 对应类型是 {program_type}，这个工具目前只处理整季/单季页面")

        root_query = apollo.get("ROOT_QUERY", {})
        series_ref = ""
        for value in root_query.values():
            if not isinstance(value, dict):
                continue
            candidate_ref = value.get("__ref", "")
            candidate = apollo.get(candidate_ref, {})
            if candidate.get("type") != "SERIES":
                continue
            if any(child.get("__ref") == program_key for child in candidate.get("children", [])):
                series_ref = candidate_ref
                break

        if not series_ref:
            fail("当前页面中没有找到对应的 SERIES 信息")

        series = apollo[series_ref]
        series_local_title = (series.get("title") or {}).get("local")
        series_eng_title = (series.get("title") or {}).get("eng")
        raw_series_title = (
            series_eng_title
            or series_local_title
            or (program.get("title") or {}).get("eng")
            or (program.get("title") or {}).get("local")
            or (program.get("seo") or {}).get("subtitle")
            or self.program_id
        )
        series_title = sanitize_name(re.sub(r"\s+S\d+$", "", raw_series_title, flags=re.I))
        display_title = join_display_title(
            series_local_title,
            series_eng_title or (program.get("title") or {}).get("eng"),
        ) or series_title
        seasons: list[SeasonInfo] = []
        for child in series.get("children", []):
            season_ref = child.get("__ref", "")
            season_data = apollo.get(season_ref, {})
            season_short = (season_data.get("title") or {}).get("short", "")
            season_number = self.extract_season_number(season_short)
            if not season_number:
                continue
            season_id = season_ref.replace("Program:", "", 1)
            seasons.append(
                SeasonInfo(
                    season_number=season_number,
                    season_id=season_id,
                    season_url=f"https://www.catchplay.com/{self.region}/video/{season_id}",
                    series_title=series_title,
                    display_title=display_title,
                    episode_count=len(season_data.get("children", [])),
                )
            )

        if not seasons:
            fail("没有解析到任何 season 信息")

        seasons.sort(key=lambda item: item.season_number)
        return seasons

    def get_movie_info(self) -> MovieInfo | None:
        page_data = self.fetch_page_data()
        apollo = page_data["props"]["apolloState"]
        program_key = f"Program:{self.program_id}"
        program = apollo.get(program_key, {})
        if program.get("type") != "MOVIE":
            return None

        local_title = (program.get("title") or {}).get("local")
        eng_title = (program.get("title") or {}).get("eng")
        title = (
            eng_title
            or local_title
            or (program.get("title") or {}).get("eng")
            or self.program_id
        )
        release_year = str(program.get("releaseYear") or "").strip()
        return MovieInfo(
            movie_id=self.program_id,
            title=title,
            display_title=join_display_title(local_title, eng_title) or title,
            release_year=release_year,
        )

    def get_target_seasons(self) -> list[SeasonInfo]:
        seasons = self.get_available_seasons()
        available_numbers = {season.season_number for season in seasons}
        current_season = next(
            (season for season in seasons if season.season_id == self.program_id),
            None,
        )
        if not current_season:
            fail("无法定位当前页面对应的 season")

        if self.season_filter:
            invalid = sorted(self.season_filter - available_numbers)
            if invalid:
                fail(f"请求的 season 不存在: {invalid}，当前可用 season: {sorted(available_numbers)}")
            selected_numbers = self.season_filter
        else:
            selected_numbers = {current_season.season_number}

        selected = [season for season in seasons if season.season_number in selected_numbers]
        info(
            f"识别到剧集: {current_season.display_title}，共 {len(seasons)} 季；本次下载 season: "
            f"{[season.season_number for season in selected]}"
        )
        return selected

    def get_season_episodes(self, season: SeasonInfo) -> list[Episode]:
        page_data = self.fetch_page_data(season.season_url)
        apollo = page_data["props"]["apolloState"]
        season_key = f"Program:{season.season_id}"
        season_data = apollo.get(season_key)
        if not isinstance(season_data, dict) or season_data.get("type") != "SEASON":
            fail(f"打开 season {season.season_number} 页面后，没有找到有效的 SEASON 数据")

        episodes: list[Episode] = []
        for index, child in enumerate(season_data.get("children", []), start=1):
            ref = child.get("__ref")
            if not ref or ref not in apollo:
                fail(f"season {season.season_number} 的第 {index} 集数据不完整")
            episode_data = apollo[ref]
            episode_id = ref.replace("Program:", "", 1)
            episode_title_local = ((episode_data.get("title") or {}).get("local") or f"Episode {index}").strip()
            episode = Episode(
                season_number=season.season_number,
                episode_number=index,
                episode_id=episode_id,
                series_title=season.series_title,
                episode_title_local=episode_title_local,
            )
            if self.episode_filter and index not in self.episode_filter:
                continue
            episodes.append(episode)

        if not episodes:
            fail(f"season {season.season_number} 没有匹配到任何要下载的剧集")

        info(
            f"Season {season.season_number} 共 {len(season_data.get('children', []))} 集，"
            f"本次下载 {len(episodes)} 集"
        )
        if self.episode_filter:
            info(f"按参数筛选集数: {sorted(self.episode_filter)}")
        return episodes

    @staticmethod
    def extract_season_number(season_short: str) -> int:
        match = re.search(r"(\d+)", season_short or "")
        return int(match.group(1)) if match else 1

    def get_play_data(self, episode_id: str) -> dict:
        headers = {
            "asiaplay-app-version": "3.0.141.4547",
            "asiaplay-device-type": "WEB_PC",
            "asiaplay-os-type": "Windows_Chrome",
            "asiaplay-os-version": "10,148.0.0.0",
            "content-type": "application/json;charset=UTF-8",
            "authorization": f"Bearer {self.get_access_token()}",
            "user-agent": USER_AGENT,
        }
        payload = {
            "force": False,
            "programType": "Video",
            "videoId": episode_id,
            "watchType": "movie",
        }
        response = self.session.post(PLAY_URL, headers=headers, json=payload, timeout=20)
        if response.status_code == 400:
            data = self.safe_json(response, "play 接口返回了非 JSON 错误")
            message = data.get("message", "")
            if "account null is not found" in message.lower():
                fail("登录态无效或未登录，play 接口返回 account null is not found")
        self.ensure_ok(response, "调用 play 接口失败")
        data = self.safe_json(response, "play 接口响应不是有效 JSON")
        if data.get("code") not in (0, "0", None):
            fail(f"play 接口返回错误: {data.get('message') or data}")
        return data["data"]

    def get_media_info(self, play_video_id: str, play_token: str) -> dict:
        headers = {
            "asiaplay-os-type": "chrome",
            "asiaplay-device-model": "windows",
            "asiaplay-app-version": "3.0",
            "authorization": f"Bearer {play_token}",
            "user-agent": USER_AGENT,
            "asiaplay-platform": "desktop",
            "asiaplay-os-version": "148.0.0",
            "asiaplay-device-type": "web",
            "referer": "https://www.catchplay.com/",
        }
        url = MEDIA_INFO_URL.format(video_id=play_video_id)
        response = self.session.get(url, headers=headers, timeout=20)
        self.ensure_ok(response, "调用 mediaInfo 接口失败")
        return self.safe_json(response, "mediaInfo 响应不是有效 JSON")

    def select_text_tracks_from_mpd(self, mpd_url: str) -> list[TextTrack]:
        response = self.session.get(
            mpd_url,
            headers={"Referer": "https://www.catchplay.com/", "User-Agent": USER_AGENT},
            timeout=30,
        )
        self.ensure_ok(response, "下载 MPD 失败")
        root = ET.fromstring(response.text)
        tracks: list[TextTrack] = []
        for adaptation in root.findall(".//mpd:AdaptationSet", NS):
            if adaptation.get("contentType") != "text":
                continue
            language = adaptation.get("lang", "").strip()
            representation = adaptation.find("mpd:Representation", NS)
            if representation is None:
                continue
            if representation.get("codecs") != "wvtt":
                continue
            segment_template = representation.find("mpd:SegmentTemplate", NS)
            if segment_template is None:
                continue

            timeline = segment_template.find("mpd:SegmentTimeline", NS)
            if timeline is None:
                continue

            init_url = segment_template.get("initialization", "")
            media_pattern = segment_template.get("media", "")
            start_number = int(segment_template.get("startNumber", "1"))
            timescale = int(segment_template.get("timescale", "1000"))
            segment_numbers = self.expand_segment_numbers(timeline, start_number)
            track = TextTrack(
                language=language,
                init_url=init_url,
                media_pattern=media_pattern,
                start_number=start_number,
                timescale=timescale,
                segment_numbers=segment_numbers,
            )
            if self.languages and not (build_language_aliases(language) & self.languages):
                continue
            tracks.append(track)

        if not tracks:
            if self.languages:
                fail(f"没有匹配到指定语言字幕: {sorted(self.languages)}")
            fail("MPD 中没有发现可下载的 WVTT 字幕轨")

        debug(self.debug_enabled, f"选择字幕轨: {[track.language for track in tracks]}")
        return tracks

    @staticmethod
    def expand_segment_numbers(timeline: ET.Element, start_number: int) -> list[int]:
        numbers: list[int] = []
        current = start_number
        for s_elem in timeline.findall("mpd:S", NS):
            repeat = int(s_elem.get("r", "0"))
            count = repeat + 1
            for _ in range(count):
                numbers.append(current)
                current += 1
        return numbers

    def download_track_to_vtt(self, track: TextTrack, temp_root: Path) -> Path:
        track_dir = temp_root / sanitize_name(track.language or "unknown")
        track_dir.mkdir(parents=True, exist_ok=True)

        init_path = track_dir / "init.mp4"
        init_path.write_bytes(self.fetch_binary(track.init_url))

        segment_jobs = [
            (
                number,
                track.media_pattern.replace("$Number$", str(number)),
                track_dir / f"{number}.mp4",
            )
            for number in track.segment_numbers
        ]
        self.download_segments(segment_jobs)

        args = CmdArgs()
        args.debug = self.debug_enabled
        args.type = "wvtt"
        args.timescale = track.timescale
        args.init_path = str(init_path)
        args.segments_path = str(track_dir)
        args.segment_time = 0.0
        pyshaka_parse(args)
        return track_dir.with_suffix(".vtt")

    def download_segments(self, segment_jobs: list[tuple[int, str, Path]]) -> None:
        if not segment_jobs:
            return

        worker_count = min(self.segment_workers, len(segment_jobs))
        debug(
            self.debug_enabled,
            f"字幕分片 {len(segment_jobs)} 个，使用 {worker_count} 个并发线程下载",
        )

        def job_runner(job: tuple[int, str, Path]) -> None:
            _, url, path = job
            path.write_bytes(self.fetch_binary(url))

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            for index, _ in enumerate(executor.map(job_runner, segment_jobs), start=1):
                if self.debug_enabled and (
                    index == 1 or index == len(segment_jobs) or index % 200 == 0
                ):
                    debug(
                        self.debug_enabled,
                        f"已完成字幕分片下载 {index}/{len(segment_jobs)}",
                    )

    def get_segment_session(self) -> requests.Session:
        session = getattr(self._segment_thread_local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(
                {
                    "Referer": "https://www.catchplay.com/",
                    "User-Agent": USER_AGENT,
                }
            )
            self._segment_thread_local.session = session
        return session

    def get_direct_segment_session(self) -> requests.Session:
        session = getattr(self._segment_thread_local, "direct_session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(
                {
                    "Referer": "https://www.catchplay.com/",
                    "User-Agent": USER_AGENT,
                }
            )
            self._segment_thread_local.direct_session = session
        return session

    def fetch_binary(self, url: str) -> bytes:
        last_error: Exception | None = None
        for attempt in range(1, 5):
            try:
                response = self.get_segment_session().get(url, timeout=30)
                self.ensure_ok(response, f"下载分片失败: {url[:120]}")
                return response.content
            except ProxyError as exc:
                last_error = exc
                debug(self.debug_enabled, f"代理下载失败，尝试直连 fallback，第 {attempt} 次: {url[:120]}")
                try:
                    response = self.get_direct_segment_session().get(url, timeout=30)
                    self.ensure_ok(response, f"下载分片失败: {url[:120]}")
                    return response.content
                except RequestException as direct_exc:
                    last_error = direct_exc
            except RequestException as exc:
                last_error = exc

            if attempt < 4:
                time.sleep(min(0.8 * attempt, 2.5))

        if last_error:
            raise last_error
        fail(f"下载分片失败: {url[:120]}")
        return b""

    def convert_vtt_to_srt(self, source_path: Path, output_path: Path) -> None:
        subs = pysubs2.load(str(source_path))
        subs.save(str(output_path))

    def download_episode_subtitles(self, episode: Episode) -> None:
        play_data = self.get_play_data(episode.episode_id)
        media_info = self.get_media_info(play_data["catchplayVideoId"], play_data["playToken"])
        mpd_url = media_info.get("videoUrl")
        if not mpd_url:
            fail(f"{episode.file_stem} 的 mediaInfo 中没有 videoUrl")

        target_folder = self.output_dir / sanitize_name(f"{episode.series_title}.S{episode.season_number:02d}")
        target_folder.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="catchplay_", dir=str(target_folder)))
        try:
            tracks = self.select_text_tracks_from_mpd(mpd_url)
            for track in tracks:
                lang = track.language
                info(f"下载 {episode.file_stem} [{track.language}]")
                vtt_path = self.download_track_to_vtt(track, temp_root)
                output_path = target_folder / f"{episode.file_stem}.{lang}.srt"
                self.convert_vtt_to_srt(vtt_path, output_path)
                info(f"已保存: {output_path}")
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    def download_movie_subtitles(self, movie: MovieInfo) -> None:
        play_data = self.get_play_data(movie.movie_id)
        media_info = self.get_media_info(play_data["catchplayVideoId"], play_data["playToken"])
        mpd_url = media_info.get("videoUrl")
        if not mpd_url:
            fail(f"{movie.file_stem} 的 mediaInfo 中没有 videoUrl")

        target_folder = self.output_dir / sanitize_name(movie.file_stem)
        target_folder.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="catchplay_", dir=str(target_folder)))
        try:
            tracks = self.select_text_tracks_from_mpd(mpd_url)
            for track in tracks:
                lang = track.language
                info(f"下载 {movie.file_stem} [{track.language}]")
                vtt_path = self.download_track_to_vtt(track, temp_root)
                output_path = target_folder / f"{movie.file_stem}.{lang}.srt"
                self.convert_vtt_to_srt(vtt_path, output_path)
                info(f"已保存: {output_path}")
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    def run(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        movie = self.get_movie_info()
        if movie:
            if movie.release_year:
                info(f"识别到电影: {movie.display_title} ({movie.release_year})")
            else:
                info(f"识别到电影: {movie.display_title}")
            self.download_movie_subtitles(movie)
            return
        for season in self.get_target_seasons():
            for episode in self.get_season_episodes(season):
                self.download_episode_subtitles(episode)

    @staticmethod
    def ensure_ok(response: requests.Response, message: str) -> None:
        if response.ok:
            return
        detail = response.text[:500].strip()
        fail(f"{message}，HTTP {response.status_code}: {detail}")

    @staticmethod
    def safe_json(response: requests.Response, error_message: str) -> dict:
        try:
            return response.json()
        except json.JSONDecodeError:
            fail(error_message)
        return {}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="catchplay_subtitle_downloader",
        description="批量下载 CATCHPLAY 单季字幕并自动转换为 SRT。",
    )
    parser.add_argument("url", help="CATCHPLAY 单季页面 URL")
    parser.add_argument(
        "-o",
        "--output",
        default="output",
        help="输出目录，默认: ./output",
    )
    parser.add_argument(
        "--cookie",
        help="直接传入 connect.sid 的值",
    )
    parser.add_argument(
        "--cookie-file",
        type=Path,
        default=DEFAULT_COOKIE_PATH,
        help=f"cookies.txt 路径，默认: {DEFAULT_COOKIE_PATH}",
    )
    parser.add_argument(
        "-l",
        "--languages",
        default="all",
        help="字幕语言，逗号分隔；默认 all。常见值: all, zh-TW, en, ja",
    )
    parser.add_argument(
        "-s",
        "--season",
        "--seasons",
        dest="seasons",
        help="下载指定 season，支持 1,2,1-3；默认当前页面这一季",
    )
    parser.add_argument(
        "-e",
        "--episodes",
        help="下载指定集数，支持 1,3,5-8",
    )
    parser.add_argument(
        "-j",
        "--segment-workers",
        type=int,
        default=32,
        help="字幕分片下载并发数，默认 32",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="输出调试信息",
    )
    return parser


def normalize_languages(raw: str) -> set[str]:
    raw = raw.strip()
    if not raw or raw.lower() == "all":
        return set()
    languages: set[str] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        languages.update(build_language_aliases(item))
    return languages


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    downloader = CatchplaySubtitleDownloader(
        url=args.url,
        output_dir=Path(args.output).resolve(),
        cookie_value=args.cookie,
        cookie_file=args.cookie_file,
        languages=normalize_languages(args.languages),
        season_filter=parse_season_selection(args.seasons),
        episode_filter=parse_episode_selection(args.episodes),
        segment_workers=args.segment_workers,
        debug_enabled=args.debug,
    )
    downloader.run()


if __name__ == "__main__":
    main()
