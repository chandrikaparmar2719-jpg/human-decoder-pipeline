import json
import time
from pathlib import Path
import requests


def upload_to_youtube(
    mp4_path: Path,
    access_token: str,
    title: str,
    description: str,
    tags_csv: str,
    is_short: bool = True,
) -> str:
    tags = [t.strip() for t in (tags_csv or "").split(",") if t.strip()][:15]
    final_title = (title or "Human Decoder").strip()[:100]
    final_desc = (description or "").strip()
    if is_short and "#shorts" not in final_desc.lower():
        final_desc = f"{final_desc}\n\n#shorts".strip()

    metadata = {
        "snippet": {
            "title": final_title,
            "description": final_desc[:5000],
            "tags": tags,
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
        },
    }

    init_resp = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "video/mp4",
            "X-Upload-Content-Length": str(mp4_path.stat().st_size),
        },
        data=json.dumps(metadata),
        timeout=60,
    )
    init_resp.raise_for_status()
    upload_url = init_resp.headers.get("Location")
    if not upload_url:
        raise RuntimeError("YouTube resumable upload did not return Location header")

    with open(mp4_path, "rb") as fh:
        up_resp = requests.put(
            upload_url,
            headers={"Content-Type": "video/mp4"},
            data=fh,
            timeout=600,
        )
    up_resp.raise_for_status()
    video_id = up_resp.json().get("id")
    if not video_id:
        raise RuntimeError(f"YouTube upload succeeded without video id: {up_resp.text}")
    return (
        f"https://youtube.com/shorts/{video_id}"
        if is_short
        else f"https://youtu.be/{video_id}"
    )


def upload_to_facebook_reel(
    mp4_path: Path,
    page_id: str,
    page_token: str,
    caption: str,
) -> str:
    graph_base = f"https://graph.facebook.com/v21.0/{page_id}/video_reels"

    start_resp = requests.post(
        graph_base,
        data={"upload_phase": "start", "access_token": page_token},
        timeout=30,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data["upload_url"]

    with open(mp4_path, "rb") as fh:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {page_token}",
                "offset": "0",
                "file_size": str(mp4_path.stat().st_size),
            },
            data=fh,
            timeout=600,
        )
    up_resp.raise_for_status()

    finish_resp = requests.post(
        graph_base,
        data={
            "access_token": page_token,
            "video_id": video_id,
            "upload_phase": "finish",
            "video_state": "PUBLISHED",
            "description": (caption or "").strip()[:2000],
        },
        timeout=60,
    )
    finish_resp.raise_for_status()
    return f"https://www.facebook.com/reel/{video_id}"


def upload_to_instagram_reel(
    ig_user_id: str,
    page_token: str,
    video_url: str,
    caption: str,
) -> str:
    # Probe accessibility first so private-repo/auth blocks fail loudly with context.
    probe = requests.head(video_url, allow_redirects=True, timeout=30)
    if probe.status_code >= 400:
        raise RuntimeError(
            f"IG video_url is not publicly reachable (HTTP {probe.status_code}): {video_url}"
        )

    time.sleep(5)

    create_resp = requests.post(
        f"https://graph.facebook.com/v21.0/{ig_user_id}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": (caption or "").strip()[:2200],
            "share_to_feed": "true",
            "access_token": page_token,
        },
        timeout=60,
    )
    create_resp.raise_for_status()
    creation_id = create_resp.json().get("id")
    if not creation_id:
        raise RuntimeError(f"IG container creation failed: {create_resp.text}")

    status_code = ""
    last_payload: dict = {}
    for _ in range(36):
        time.sleep(10)
        status_resp = requests.get(
            f"https://graph.facebook.com/v21.0/{creation_id}",
            params={"fields": "status,status_code", "access_token": page_token},
            timeout=30,
        )
        status_resp.raise_for_status()
        last_payload = status_resp.json()
        status_code = str(last_payload.get("status_code", "")).upper()
        if status_code == "FINISHED":
            break
        if status_code == "ERROR":
            raise RuntimeError(
                f"IG media container errored: {json.dumps(last_payload)}"
            )

    if status_code != "FINISHED":
        raise RuntimeError(
            f"IG media container timed out: {json.dumps(last_payload)}"
        )

    pub_resp = requests.post(
        f"https://graph.facebook.com/v21.0/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": page_token},
        timeout=60,
    )
    pub_resp.raise_for_status()
    media_id = pub_resp.json().get("id") or creation_id
    return f"https://www.instagram.com/reel/{media_id}/"
def upload_youtube_thumbnail(
    youtube_url_or_id: str,
    thumb_path: Path,
    access_token: str,
) -> None:
    vid = youtube_url_or_id.strip()
    if "v=" in vid:
        vid = vid.split("v=", 1)[1].split("&", 1)[0]
    elif "/" in vid:
        vid = vid.rstrip("/").split("/")[-1]

    with open(thumb_path, "rb") as fh:
        resp = requests.post(
            "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
            params={"videoId": vid, "uploadType": "media"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "image/jpeg",
            },
            data=fh,
            timeout=60,
        )
    resp.raise_for_status()
