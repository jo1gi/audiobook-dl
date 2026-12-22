from .source import Source
from audiobookdl import AudiobookFile, Chapter, logging, AudiobookMetadata, Cover, Audiobook

from typing import List, Optional, Tuple
import base64
from Crypto.Cipher import AES

LOGIN_URL = "https://www.chirpbooks.com/users/sign_in"

class ChirpSource(Source):
    match = [
        r"https://www.chirpbooks.com/player/\d+"
    ]
    names = [ "Chirp" ]
    headers = {
        "content-type": "application/json"
    }


    def download(self, url: str) -> Audiobook:
        book_id = int(self.find_elem_in_page(url, "div.user-audiobook", "data-audiobook-id"))
        user_id = int(self.find_in_page(url, r'"id":(\d+)', 1))
        tracks = self._get_tracks(url, book_id)
        key, iv = self._create_key(url, user_id)
        audiobook = Audiobook(
            session = self._session,
            files = self.get_files(url, book_id, key, iv, tracks),
            metadata = self.get_metadata(url),
            cover = self.get_cover(url),
            chapters = self.get_chapters(tracks)
        )
        # Chirp mints audio urls lazily (see get_files) and throttles
        # per-session fetch bursts, so files must be downloaded one at a time.
        audiobook.parallel_downloads = 1
        return audiobook


    def get_metadata(self, url: str) -> AudiobookMetadata:
        title = self.find_elem_in_page(url, "title")
        metadata = AudiobookMetadata(title)
        for credit in self.find_elems_in_page(url, ".credit"):
            text = credit.text
            if text.startswith("Written by"):
                metadata.add_author(text[11:])
            elif text.startswith("Narrated by"):
                metadata.add_narrator(text[12:])
        return metadata


    def get_cover(self, url: str) -> Cover:
        cover_url = self.find_elem_in_page(url, "img.cover-image", data="src")
        cover_data = self.get(cover_url)
        return Cover(cover_data, "jpg")


    def _gql_headers(self, player_url: str) -> dict:
        """Headers for the GraphQL API.

        The audio endpoint elides the minted token (literal `...` inside
        `webPlayerMediaUrl`) unless the request carries browser-like Origin
        and Referer headers, so they are mandatory here."""
        return {
            **self.headers,
            "Origin": "https://www.chirpbooks.com",
            "Referer": player_url,
        }


    @staticmethod
    def _decrypt_audio_url(key: bytes, iv: bytes, webplayermediaurl: str) -> str:
        """Decrypt the AES-256-CBC `webPlayerMediaUrl` blob.

        The plaintext is PKCS#7 padded — the padding can be up to a FULL
        16-byte block (when the url length is an exact multiple of the block
        size). Stripping a fixed number of bytes corrupts the access token
        and every audio fetch then fails with 401 "Authorization required",
        which masquerades as rate limiting."""
        ciphertext = base64.b64decode(webplayermediaurl)
        plaintext = AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
        padding = plaintext[-1]
        if 1 <= padding <= 16 and plaintext[-padding:] == bytes([padding]) * padding:
            plaintext = plaintext[:-padding]
        url = plaintext.decode("utf8")
        if "..." in url:
            raise Exception(
                "Chirp elided the audio token: the mint request was missing "
                "Origin/Referer headers"
            )
        return url


    def get_audio_url(self, player_url: str, book_id: int, key: bytes, iv: bytes, track) -> str:
        url_resp = self.post_json(
            f"https://www.chirpbooks.com/api/graphql",
            json = {
                "operationName": "fetchAudiobookTrackUrl",
                "query": "query fetchAudiobookTrackUrl($id:ID!,$partNumber:Int!,$chapterNumber:Int!){audiobook(id:$id){track(partNumber:$partNumber,chapterNumber:$chapterNumber){webPlayerMediaUrl}}}",
                "variables": {
                    "id": book_id,
                    "chapterNumber": track["chapterNumber"],
                    "partNumber": track["partNumber"]
                }
            },
            headers = self._gql_headers(player_url)
        )
        webplayermediaurl = url_resp["data"]["audiobook"]["track"]["webPlayerMediaUrl"]
        return self._decrypt_audio_url(key, iv, webplayermediaurl)


    def get_files(self, player_url: str, book_id: int, key: bytes, iv: bytes, tracks) -> List[AudiobookFile]:
        """Build the file list with LAZY url minting.

        Chirp's minted audio tokens expire in under 2 minutes, so every url
        must be minted immediately before its download starts. Each file's
        url is therefore a callable resolved by the download loop, not a
        pre-computed string (minting all urls up-front means every track
        after the first couple downloads against an expired token).

        The audio proxy 401s unless the request mimics a real <audio>
        element: `Range: bytes=0-` plus the session cookies (sent
        automatically) and browser-like Origin/Referer. The proxy 302s to a
        signed url on wp-audio.chirpbooks.com which still requires the
        chirpbooks.com session cookies."""
        audio_headers = {
            "Range": "bytes=0-",
            "Origin": "https://www.chirpbooks.com",
            "Referer": player_url,
        }
        files = []
        for track in tracks:
            files.append(AudiobookFile(
                # Chirp serves AAC audio in an m4a container (it served mp3 in
                # the past) — the extension must match the actual codec or the
                # combine step breaks.
                ext = "m4a",
                url = lambda track=track: self.get_audio_url(
                    player_url, book_id, key, iv, track),
                title = track["displayName"],
                headers = audio_headers,
                # Range request => partial content
                expected_status_code = 206,
            ))
        return files


    def get_chapters(self, tracks) -> List[Chapter]:
        chapters = []
        for track in tracks:
            # offsetFromBookStartMs is the server-side authoritative start;
            # do NOT accumulate durationMs (drift accumulates over long books)
            chapters.append(Chapter(track["offsetFromBookStartMs"], track["displayName"]))
        return chapters


    def _create_key(self, url: str, user_id: int) -> Tuple[bytes, bytes]:
        """Creates key and iv to decrypt audio url"""
        key = bytes(self.find_elem_in_page(url, "div.user-audiobook", "data-dk"), "UTF-8")
        # Creates IV based on `user_id`
        padding = 'x'*(12-len(str(user_id)))
        padded_user_id = f"{padding}{user_id}"
        iv = base64.b64encode(bytes(padded_user_id, "UTF-8"))
        return key, iv


    def _get_tracks(self, player_url: str, book_id: int):
        response = self.post_json(
            f"https://www.chirpbooks.com/api/graphql",
            json = {
                "operationName": "fetchAudiobookTracks",
                "query": "query fetchAudiobookTracks($id:ID!){audiobook(id:$id){tracks{partNumber chapterNumber offsetFromBookStartMs durationMs displayName}}}",
                "variables": {
                    "id": book_id
                }
            },
            headers = self._gql_headers(player_url)
        )
        return response["data"]["audiobook"]["tracks"]
