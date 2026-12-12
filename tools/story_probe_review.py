"""原人工剧情未决记录与保存目录帧的只读核对；不解除未决、不创建队列或输入。"""
import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re

try:
    from .story_catalog_ocr import read_story_page, line_text
    from .story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                        read_chapter_identity, read_episode_identity)
except ImportError:
    from story_catalog_ocr import read_story_page, line_text
    from story_catalog_content import (HEADER_REGION, EPISODE_REGION, TITLE_REGION,
                                       read_chapter_identity, read_episode_identity)

NEW_REGION = (15,535,95,55)
QUANTITY_REGION = (615,560,75,60)
MAX_MANIFEST_BYTES = 32768
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
FIELDS = {"kind","target","title","status","last_observation","open_attempts",
          "play_confirm_attempts","skip_verified","rewards_verified","completion_verified",
          "production_queue_written","automatic_replay_allowed","evidence"}


@dataclass(frozen=True)
class StoryProbeSource:
    target: str
    title: str
    manifest_sha256: str
    evidence_files_verified: int


@dataclass(frozen=True)
class StoryCardListing:
    target: str
    title: str
    new_marker: str  # shown / unknown; absence is never proof of read/completed.
    displayed_quantity: int | None
    # 数量不标注货币、是否可领取或已发放。


def _digest_file(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("原剧情取证文件缺失或不是普通来源文件")
    size = path.stat().st_size
    if not 0 < size <= MAX_EVIDENCE_BYTES:
        raise ValueError("原剧情取证文件大小不在读取边界")
    data = path.read_bytes()
    if len(data) != size:
        raise ValueError("原剧情取证文件读取期间变化")
    return hashlib.sha256(data).hexdigest()


def read_manual_probe(path):
    """只校验原人工单次意图及引用，不将其变成生产active或完成任务。"""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_MANIFEST_BYTES:
        raise ValueError("原人工剧情记录缺失或大小不合法")
    raw = path.read_bytes()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("原人工剧情记录超出边界")
    def unique_object(pairs):
        result = {}
        for key,value in pairs:
            if key in result:
                raise ValueError("原人工剧情记录键重复")
            result[key] = value
        return result
    data = json.loads(raw.decode("utf8"),object_pairs_hook=unique_object)
    if type(data) is not dict or set(data) != FIELDS:
        raise ValueError("原人工剧情记录结构未适配")
    if (data["kind"] != "manual_story_probe" or data["status"] != "needs_review"
            or data["last_observation"] != "connection_error"
            or data["target"] != "part1.chapter1.episode1" or data["title"] != "序幕"):
        raise ValueError("只适配原第1部第1章序幕连线中断记录")
    if any(type(data[key]) is not int or data[key] != 1
           for key in ("open_attempts","play_confirm_attempts")):
        raise ValueError("原人工单次打开/确认次数无法核验")
    if any(data[key] is not False for key in ("skip_verified","rewards_verified","completion_verified",
                                           "production_queue_written","automatic_replay_allowed")):
        raise ValueError("原人工未决语义与已取证记录不一致")
    evidence = data["evidence"]
    if type(evidence) is not list or not 2 <= len(evidence) <= 20:
        raise ValueError("原人工来源清单缺失或超出边界")
    names = set()
    for item in evidence:
        if type(item) is not dict or set(item) != {"path","sha256"}:
            raise ValueError("原人工来源字段无法核验")
        name,digest = item["path"],item["sha256"]
        if (type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_-]+\.(?:json|png)",name)
                or name in names or type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}",digest)):
            raise ValueError("原人工来源名称或摘要非法")
        names.add(name)
        if _digest_file(path.parent/name) != digest:
            raise ValueError("原人工来源内容摘要不一致")
    if not {"manual-episode-open-intent.json","manual-play-intent.json"} <= names:
        raise ValueError("缺少原打开及播放确认单次意图")
    if path.read_bytes() != raw:
        raise ValueError("原人工记录在核验期间变化")
    return StoryProbeSource(data["target"],data["title"],hashlib.sha256(raw).hexdigest(),len(evidence))


def read_card_listing(frame, *, ocr_saved_frame):
    """只读已取证第1话槽位；NEW及数量不是执行结果凭证。"""
    if read_story_page(frame,ocr_saved_frame=ocr_saved_frame).page != "story_chapter1_episodes":
        raise ValueError("当前不是已取证第1章话数目录")
    catalog = read_chapter_identity(ocr_saved_frame(frame,HEADER_REGION,scale=4))
    episode = read_episode_identity(catalog,
        ocr_saved_frame(frame,EPISODE_REGION,scale=4),
        ocr_saved_frame(frame,TITLE_REGION,scale=4))
    if episode.target != "part1.chapter1.episode1" or episode.title != "序幕":
        raise ValueError("当前话数身份超出已取证序幕范围")
    def optional_text(region):
        try:
            return line_text(ocr_saved_frame(frame,region,scale=4),region)
        except ValueError:
            return ""
    marker = optional_text(NEW_REGION)
    quantity = optional_text(QUANTITY_REGION)
    match = re.fullmatch(r"[x×]([1-9][0-9]{0,4})",quantity)
    return StoryCardListing(episode.target,episode.title,
        "shown" if marker == "NEW" else "unknown",int(match.group(1)) if match else None)


def review_saved_probe(manifest, frame, *, ocr_saved_frame):
    """核实原取证完整性与当前目录身份；无路径可解除未决或允许重播。"""
    source = read_manual_probe(manifest)
    before = _digest_file(Path(frame))
    listing = read_card_listing(str(frame),ocr_saved_frame=ocr_saved_frame)
    if (listing.target,listing.title) != (source.target,source.title):
        raise ValueError("目录身份与原人工目标不一致")
    after = _digest_file(Path(frame))
    if before != after or read_manual_probe(manifest) != source:
        raise ValueError("核对期间保存帧或原人工来源变化")
    return {
        "status":"needs_review", "target":listing.target, "title":listing.title,
        "catalog":asdict(listing), "source_integrity_verified":True,
        "evidence_files_verified":source.evidence_files_verified,
        "manifest_sha256":source.manifest_sha256, "frame_sha256":before,
        "automatic_replay_allowed":False, "execution_result_verified":False,
        "completion_verified":False, "rewards_verified":False, "skip_verified":False,
        "queue_modified":False, "device_action":False,
        "reason":"目录目标及可见标记已读取；缺少原执行的独立跳过、领奖与完成证据，保留人工未决",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest",required=True,help="原人工未决记录；只读取，不改写")
    parser.add_argument("--frame",required=True,help="已有目录截图；不捕获或输入设备")
    args = parser.parse_args()
    try:
        from . import nav_lib
    except ImportError:
        import nav_lib
    print(json.dumps(review_saved_probe(args.manifest,args.frame,
        ocr_saved_frame=nav_lib.ocr_saved_frame),ensure_ascii=False))


if __name__ == "__main__":
    main()
