"""Posts to Instagram and the Facebook Page through Meta's Graph API, and answers Instagram messages.

One Page access token does everything: it belongs to the Facebook Page, and the
Instagram business account is linked to that Page. The token is made once in
Meta's Graph API Explorer (README: "Instagram and Facebook posts") and does not
expire. If Meta ever rejects it, every call raises MetaError, and the run tells
the owner on Telegram.

Instagram publishes in two steps: the picture's (or the Reel video's) public
address is given to Instagram, which fetches it into a "container"; once that
is ready, the container is published. Facebook takes the address and the text in one call.
Docs: https://developers.facebook.com/docs/instagram-platform/content-publishing
      https://developers.facebook.com/docs/graph-api/reference/page/photos
"""
from __future__ import annotations

import json
import logging
import time
from typing import Callable

import requests

from src.http_client import request_with_retry

log = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com/v26.0/{path}"
# Instagram usually has a picture ready within a second or two.
CONTAINER_CHECKS = 20
CONTAINER_WAIT_SECONDS = 3
# A video takes longer: Instagram downloads it and makes its own copies (usually under a minute).
VIDEO_CHECKS = 60
VIDEO_WAIT_SECONDS = 5
TOKEN_ERROR_CODE = 190   # Meta's code for an invalid or expired token
# Meta's answer when the Instagram account may not send links for now ("Invalid message id", code 508).
# It comes after Meta suspects spam; the owner lifts it with a review in the Instagram app (seen 26-28 Nov 2026).
LINKS_BLOCKED_SUBCODE = 2534122


class MetaError(Exception):
    """Meta refused the call, or could not be reached. `code` and `subcode` are Meta's numbers, when it gave them."""

    def __init__(self, text: str, code: int | None = None, subcode: int | None = None):
        super().__init__(text)
        self.code = code
        self.subcode = subcode

    @property
    def links_blocked(self) -> bool:
        """Meta refused the message because the account may not send links right now."""
        return self.subcode == LINKS_BLOCKED_SUBCODE


class MetaClient:
    def __init__(self, page_token: str, session: requests.Session | None = None,
                 sleep: Callable[[float], None] | None = None):
        self.token = page_token
        self.session = session or requests.Session()
        self.sleep = sleep or time.sleep   # tests pass a fake sleep so they don't really wait
        self._ids: dict | None = None      # whoami(), fetched once
        self.last_media_id: str | None = None   # the feed post or Reel published last (for its first comment)

    # --- who the token belongs to --------------------------------------------------

    def whoami(self) -> dict:
        """The Page and Instagram account behind the token:
        {"page_id", "page_name", "instagram_id", "instagram_username"} (the last two may be None)."""
        if self._ids is None:
            try:
                me = self._call("GET", "me", fields="id,name,instagram_business_account{id,username}")
            except MetaError as exc:
                # A person has no instagram_business_account field: the token belongs to a user, not the Page.
                if "instagram_business_account" in str(exc):
                    raise MetaError("META_PAGE_TOKEN is a User token, not the Page's token. In the Graph API "
                                    "Explorer, with the extended token in the box, run "
                                    "me/accounts?fields=name,access_token and copy the access_token shown "
                                    "next to the Page's name (README: Instagram and Facebook posts)") from None
                raise
            instagram = me.get("instagram_business_account") or {}
            self._ids = {"page_id": me["id"], "page_name": me.get("name", ""),
                         "instagram_id": instagram.get("id"), "instagram_username": instagram.get("username")}
        return self._ids

    def publishing_quota(self) -> dict:
        """How many of Instagram's 100 posts a day (through the API) are used: {"quota_usage": n, "config": {...}}."""
        data = self._call("GET", f"{self._instagram_id()}/content_publishing_limit", fields="quota_usage,config")
        return (data.get("data") or [{}])[0]

    # --- posting ----------------------------------------------------------------------

    def post_instagram(self, image_url: str, caption: str | None = None, *, story: bool = False) -> str | None:
        """Publish a picture on Instagram: a feed post with the caption, or a story.

        Returns the post's address (a story has none: returns None). The picture
        must be a JPEG at a public https address; Instagram fetches it itself.
        """
        instagram = self._instagram_id()
        fields = {"image_url": image_url}
        if story:
            fields["media_type"] = "STORIES"
        else:
            fields["caption"] = caption or ""
        container = self._call("POST", f"{instagram}/media", **fields)["id"]
        self._wait_for_container(container)
        media = self._call("POST", f"{instagram}/media_publish", creation_id=container)["id"]
        if story:
            log.info("Instagram story published (media %s)", media)
            return None
        self.last_media_id = media
        permalink = self._call("GET", media, fields="permalink").get("permalink")
        log.info("Instagram post published: %s", permalink)
        return permalink

    def post_instagram_carousel(self, image_urls: list[str], caption: str) -> str:
        """Publish several pictures as one Instagram post (a carousel, 2 to 10 pictures). Returns its address.

        Each picture gets a container of its own; a carousel container then ties
        them together and is published like a single picture.
        """
        instagram = self._instagram_id()
        children = []
        for url in image_urls:
            child = self._call("POST", f"{instagram}/media", image_url=url, is_carousel_item="true")["id"]
            self._wait_for_container(child)
            children.append(child)
        carousel = self._call("POST", f"{instagram}/media", media_type="CAROUSEL", children=",".join(children),
                              caption=caption)["id"]
        self._wait_for_container(carousel)
        media = self._call("POST", f"{instagram}/media_publish", creation_id=carousel)["id"]
        self.last_media_id = media
        permalink = self._call("GET", media, fields="permalink").get("permalink")
        log.info("Instagram carousel published: %s", permalink)
        return permalink

    def post_instagram_reel(self, video_url: str, caption: str, *, cover_url: str | None = None) -> str:
        """Publish a video as a Reel, shown in the feed and the profile grid too. Returns its address.

        The video must be an MP4 at a public https address (Instagram fetches it); cover_url is
        the picture the grid shows for it. Docs:
        https://developers.facebook.com/docs/instagram-platform/content-publishing#reels-posts
        """
        instagram = self._instagram_id()
        fields = {"media_type": "REELS", "video_url": video_url, "caption": caption, "share_to_feed": "true"}
        if cover_url:
            fields["cover_url"] = cover_url
        container = self._call("POST", f"{instagram}/media", **fields)["id"]
        self._wait_for_container(container, checks=VIDEO_CHECKS, wait=VIDEO_WAIT_SECONDS, what="the video")
        media = self._call("POST", f"{instagram}/media_publish", creation_id=container)["id"]
        self.last_media_id = media
        permalink = self._call("GET", media, fields="permalink").get("permalink")
        log.info("Instagram Reel published: %s", permalink)
        return permalink

    def post_instagram_video_story(self, video_url: str) -> None:
        """Publish a video (the Reel's MP4) as a story. A story has no caption and no address.

        Instagram takes the same MP4 as for a Reel (9:16, under 60 seconds). Docs:
        https://developers.facebook.com/docs/instagram-platform/content-publishing#stories-posts
        """
        instagram = self._instagram_id()
        container = self._call("POST", f"{instagram}/media", media_type="STORIES", video_url=video_url)["id"]
        self._wait_for_container(container, checks=VIDEO_CHECKS, wait=VIDEO_WAIT_SECONDS, what="the video")
        media = self._call("POST", f"{instagram}/media_publish", creation_id=container)["id"]
        log.info("Instagram video story published (media %s)", media)

    def comment_on_last_instagram_post(self, text: str) -> str | None:
        """Write a comment, as the account itself, under the feed post or Reel this client
        published last (the stories don't count). Returns the comment's id, or None when nothing
        was published. Needs the instagram_manage_comments permission."""
        if not self.last_media_id:
            return None
        return self._call("POST", f"{self.last_media_id}/comments", message=text)["id"]

    def post_facebook(self, image_url: str, message: str) -> str:
        """Publish a picture with text on the Page. Returns the post's address."""
        page = self.whoami()["page_id"]
        result = self._call("POST", f"{page}/photos", url=image_url, message=message)
        post_id = result.get("post_id") or result["id"]
        address = f"https://www.facebook.com/{post_id}"
        log.info("Facebook post published: %s", address)
        return address

    def post_facebook_album(self, image_urls: list[str], message: str) -> str:
        """Publish several pictures as one Page post. Returns the post's address.

        The pictures are uploaded unpublished first, then one post carries them all.
        """
        page = self.whoami()["page_id"]
        fields = {"message": message}
        for number, url in enumerate(image_urls):
            photo = self._call("POST", f"{page}/photos", url=url, published="false")["id"]
            fields[f"attached_media[{number}]"] = json.dumps({"media_fbid": photo})
        post_id = self._call("POST", f"{page}/feed", **fields)["id"]
        address = f"https://www.facebook.com/{post_id}"
        log.info("Facebook post with %d pictures published: %s", len(image_urls), address)
        return address

    # --- private messages (src/instagram_dm.py) -------------------------------------------

    def send_instagram_message(self, recipient: str, text: str) -> str:
        """Send a private message on Instagram to `recipient` (their Instagram id, from the webhook).
        Returns the message's id. Instagram only allows this within 24 hours of their last message.

        Needs the instagram_manage_messages permission on the token. Docs:
        https://developers.facebook.com/docs/messenger-platform/instagram/features/send-message
        """
        page = self.whoami()["page_id"]
        result = self._call("POST", f"{page}/messages", recipient=json.dumps({"id": recipient}),
                            message=json.dumps({"text": text}), messaging_type="RESPONSE")
        return result.get("message_id", "")

    def send_instagram_private_reply(self, comment_id: str, text: str) -> tuple[str, str]:
        """Send a private message to the person who wrote the comment `comment_id` under one of our
        posts. Returns (their Instagram id, the message's id). Instagram allows one such message
        per comment, within 7 days of the comment; more only after they write back.

        Needs instagram_manage_comments next to instagram_manage_messages on the token. Docs:
        https://developers.facebook.com/docs/messenger-platform/instagram/features/private-replies
        """
        page = self.whoami()["page_id"]
        result = self._call("POST", f"{page}/messages", recipient=json.dumps({"comment_id": comment_id}),
                            message=json.dumps({"text": text}))
        return result.get("recipient_id", ""), result.get("message_id", "")

    def reply_to_instagram_comment(self, comment_id: str, text: str) -> str:
        """Answer a comment under one of our posts, in public, under that comment. Returns the reply's id.

        Needs instagram_manage_comments on the token. Docs:
        https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment/replies
        """
        return self._call("POST", f"{comment_id}/replies", message=text).get("id", "")

    def send_instagram_typing(self, recipient: str) -> None:
        """Show `recipient` the "typing..." dots while the reply is being written (they last about 20s)."""
        page = self.whoami()["page_id"]
        self._call("POST", f"{page}/messages", recipient=json.dumps({"id": recipient}), sender_action="typing_on")

    def _wait_for_container(self, container: str, *, checks: int = CONTAINER_CHECKS,
                            wait: float = CONTAINER_WAIT_SECONDS, what: str = "the picture") -> None:
        """Instagram fetches the picture (or video) in the background: wait until it says FINISHED."""
        for check in range(checks):
            status = self._call("GET", container, fields="status_code,status")
            code = status.get("status_code")
            if code == "FINISHED":
                return
            if code in ("ERROR", "EXPIRED"):
                raise MetaError(f"Instagram could not take {what} ({code}): {status.get('status', 'no details')}")
            self.sleep(wait)
        raise MetaError(f"Instagram did not finish preparing {what} in {checks * wait:g}s")

    def _instagram_id(self) -> str:
        instagram = self.whoami()["instagram_id"]
        if not instagram:
            raise MetaError(f"No Instagram account is linked to the Page {self.whoami()['page_name']!r}")
        return instagram

    # --- one Graph API call ----------------------------------------------------------

    def _call(self, method: str, path: str, **params: str) -> dict:
        """GET or POST graph.facebook.com/<path>. Returns the JSON answer, or raises MetaError.

        The token travels in a header, never in the address, so it is in no log.
        """
        url = GRAPH_URL.format(path=path)
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            if method == "GET":
                response = request_with_retry(self.session, "GET", url, params=params, headers=headers)
            else:
                response = request_with_retry(self.session, "POST", url, data=params, headers=headers)
        except requests.RequestException as exc:
            raise MetaError(f"Could not reach Meta ({type(exc).__name__})") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = body.get("error") if isinstance(body, dict) else None
        if response.status_code != 200 or error:
            error = error or {}
            # The subcode says more than the code: Meta reuses one code for different refusals.
            subcode = f", subcode {error['error_subcode']}" if error.get("error_subcode") else ""
            text = f"Meta refused the call (HTTP {response.status_code}, code {error.get('code', '?')}{subcode}): " \
                   f"{error.get('message', 'no details')}"
            if error.get("code") == TOKEN_ERROR_CODE:
                text += " — META_PAGE_TOKEN is no longer valid; make a new one (README: Instagram and Facebook posts)"
            raise MetaError(text, error.get("code"), error.get("error_subcode"))
        return body
