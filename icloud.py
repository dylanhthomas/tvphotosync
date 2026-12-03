"""Client for reading a *public* iCloud Shared Album.

Shared albums created (or converted) on iOS 26+ are served by CloudKit rather
than the old "sharedstreams" API. Their public link looks like

    https://photos.icloud.com/shared/album/<KEY>

and no Apple login is needed to read them:

  records/resolve  -> exchanges the link KEY for the album's zone, its
                      database partition host and a short-lived access token
  records/query    -> pages through the album's assets (CPLAsset) and their
                      originals (CPLMaster), which carry direct download URLs

Photos that were migrated from an old-style shared album keep their old
photoGuid in CPLMaster.originatingFingerprint ("<photoGuid>#<zone uuid>"), so
we keep using it as the photo id. That way state.json from before the
migration still matches and nothing is uploaded twice.
"""

import base64
import json
import re

import requests

_CK_BASE = "https://ckdatabasews.icloud.com/database/1/com.apple.photos.cloud/production"
_HEADERS = {"Content-Type": "text/plain", "Origin": "https://photos.icloud.com"}
_PAGE = 100  # assets per query page (each comes with its master record)
# Best first: the original, then Apple's full-size and medium JPEG renders.
_RESOURCES = ("resOriginalRes", "resJPEGFullRes", "resJPEGMedRes")


def album_key(token_or_url):
    """Accept either the bare KEY or the full public link."""
    m = re.search(r"/shared/album/([^/?#]+)", token_or_url)
    return m.group(1) if m else token_or_url.strip().strip("/")


_EXT = {"public.jpeg": ".jpg", "public.heic": ".heic", "public.png": ".png"}


def _is_video(item_type):
    t = (item_type or "").lower()
    return "movie" in t or "mpeg-4" in t or "video" in t or t.endswith(".avi")


class SharedAlbum:
    def __init__(self, token, session=None):
        self.key = album_key(token)
        self.session = session or requests.Session()
        self._zone = None
        self._query_url = None
        self._access_token = None

    def _post(self, url, body, params=None):
        resp = self.session.post(url, params={"remapEnums": "true", **(params or {})},
                                 data=json.dumps(body), headers=_HEADERS, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def _resolve(self):
        data = self._post(f"{_CK_BASE}/public/records/resolve",
                          {"shortGUIDs": [{"value": self.key}]})
        result = (data.get("results") or [{}])[0]
        access = result.get("anonymousPublicAccess")
        if not access or "zoneID" not in result:
            raise RuntimeError(
                "Could not open the iCloud shared album. Check that Public Website is "
                f"enabled and ICLOUD_ALBUM_TOKEN is current. Apple said: {str(result)[:300]}"
            )
        self._zone = result["zoneID"]
        partition = access["databasePartition"].replace(":443", "").rstrip("/")
        self._query_url = f"{partition}/database/1/com.apple.photos.cloud/production/shared/records/query"
        self._access_token = access["token"]

    def _query_page(self, start_rank):
        body = {
            "query": {
                "recordType": "CPLAssetAndMasterByAddedDate",
                "filterBy": [
                    {"fieldName": "startRank", "comparator": "EQUALS",
                     "fieldValue": {"type": "INT64", "value": start_rank}},
                    {"fieldName": "direction", "comparator": "EQUALS",
                     "fieldValue": {"type": "STRING", "value": "ASCENDING"}},
                ],
            },
            "zoneID": self._zone,
            "resultsLimit": _PAGE * 2,
        }
        return self._post(self._query_url, body,
                          {"publicAccessAuthToken": self._access_token}).get("records", [])

    def get_photos(self):
        """Return the album's items as dicts:
        {guid, item_type, is_video, url, filename, caption}.

        url is a short-lived direct download link (None if Apple gave none).
        """
        if self._zone is None:
            self._resolve()

        assets, masters, rank = [], {}, 0
        while True:
            records = self._query_page(rank)
            page_assets = [r for r in records if r.get("recordType") == "CPLAsset"]
            for r in records:
                if r.get("recordType") == "CPLMaster":
                    masters[r["recordName"]] = r
            assets.extend(page_assets)
            if not page_assets:
                break
            rank += len(page_assets)

        photos, seen = [], set()
        for a in assets:
            af = a.get("fields", {})
            if a.get("deleted") or _val(af, "isDeleted") or _val(af, "isExpunged"):
                continue
            master_ref = _val(af, "masterRef") or {}
            m = masters.get(master_ref.get("recordName"))
            if not m:
                continue
            mf = m.get("fields", {})
            guid = (_val(mf, "originatingFingerprint") or "").split("#")[0] or m["recordName"]
            if guid in seen:
                continue
            seen.add(guid)
            item_type = _val(mf, "itemType")
            # Migrated photos keep e.g. "IMG_1.HEIC" though the stored file is a JPEG,
            # so name the upload after what it really is.
            stem = (_decode_name(_val(mf, "filenameEnc")) or guid).rsplit(".", 1)[0]
            filename = stem + _EXT.get(item_type, ".jpg")
            url = None
            for res in _RESOURCES:
                dl = (_val(mf, res) or {}).get("downloadURL")
                if dl:
                    url = dl.replace("${f}", requests.utils.quote(filename))
                    break
            photos.append({
                "guid": guid,
                "item_type": item_type,
                "is_video": _is_video(item_type),
                "url": url,
                "filename": filename,
                "caption": _decode_name(_val(af, "captionEnc")) or "",
            })
        return photos


def _val(fields, name):
    return (fields.get(name) or {}).get("value")


def _decode_name(enc):
    """filenameEnc/captionEnc are plain base64 (not encrypted) for shared albums."""
    if not enc:
        return None
    try:
        text = base64.b64decode(enc).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return None if text.startswith("bplist") else text


if __name__ == "__main__":
    # Verification helper: python icloud.py <ALBUM_TOKEN or public link>
    import sys

    photos = SharedAlbum(sys.argv[1]).get_photos()
    print(f"{len(photos)} item(s) in album")
    for p in photos[:5]:
        print(f"  {p['guid']}  {p['filename']}  type={p['item_type']}  url={'yes' if p['url'] else 'no'}")
