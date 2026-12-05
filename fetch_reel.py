import json
import os
import re
import sys
from pathlib import Path
 
import instaloader
 
URL_PATTERN = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|p|tv)/([\w-]+)")
 
 
def get_shortcode(url):
    match = URL_PATTERN.search(url)
    if not match:
        raise ValueError("Not a valid Instagram reel or post URL")
    return match.group(1)
 
 
def make_loader(folder):
    loader = instaloader.Instaloader(
        dirname_pattern=str(folder),
        download_video_thumbnails=False,
        download_comments=False,
        save_metadata=False,
        post_metadata_txt_pattern="",
    )
    username = os.getenv("IG_USERNAME")
    if username:
        loader.load_session_from_file(username)
    return loader
 
 
def get_location(post):
    try:
        location = post.location
    except Exception:
        return None
    if location is None:
        return None
    return {
        "name": location.name,
        "lat": location.lat,
        "lng": location.lng,
    }
 
 
def fetch_reel(url, out_dir="downloads"):
    shortcode = get_shortcode(url)
    folder = Path(out_dir) / shortcode
    folder.mkdir(parents=True, exist_ok=True)
 
    loader = make_loader(folder)
    post = instaloader.Post.from_shortcode(loader.context, shortcode)
    loader.download_post(post, target=shortcode)
 
    data = {
        "url": url,
        "shortcode": shortcode,
        "owner": post.owner_username,
        "posted_at": post.date_utc.isoformat(),
        "is_video": post.is_video,
        "caption": post.caption,
        "hashtags": list(post.caption_hashtags),
        "mentions": list(post.caption_mentions),
        "location": get_location(post),
        "media_files": sorted(p.name for p in folder.iterdir() if p.suffix in {".mp4", ".jpg"}),
    }
 
    (folder / "metadata.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return data
 
 
if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python fetch_reel.py <instagram_url>")
    print(json.dumps(fetch_reel(sys.argv[1]), indent=2, ensure_ascii=False))
 