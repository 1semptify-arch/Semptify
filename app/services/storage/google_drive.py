"""
Semptify 5.0 - Google Drive Storage Provider
Async Google Drive client using httpx and Google OAuth2.
"""

import json
import logging
import secrets
from datetime import datetime

import httpx

from app.core.path_utils import normalize_cloud_path
from app.core.utc import utc_now
from app.services.storage.base import FILE_ID_REFERENCE_PREFIX, StorageAuthError, StorageFile, StorageProvider

logger = logging.getLogger(__name__)


class GoogleDriveProvider(StorageProvider):
    """
    Google Drive storage provider.
    Uses OAuth2 access token for API calls.
    """

    BASE_URL = "https://www.googleapis.com/drive/v3"
    UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3"
    supports_file_id_download = True

    def __init__(self, access_token: str, refresh_token: str | None = None):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self._folder_cache: dict[str, str] = {}  # path -> folder_id

    @property
    def provider_name(self) -> str:
        return "google_drive"

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }

    def _escape_drive_query_value(self, value: str) -> str:
        """Escape a value for Google Drive search queries."""
        return value.replace("'", "\\'")

    def _normalize_folder_path(self, folder_path: str) -> str:
        return normalize_cloud_path(folder_path)

    def _normalize_file_path(self, file_path: str) -> str:
        return normalize_cloud_path(file_path)

    async def is_connected(self) -> bool:
        """Check if Google Drive is accessible."""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.BASE_URL}/about",
                    headers=self._headers(),
                    params={"fields": "user"},
                    timeout=10.0,
                )
                return response.status_code == 200
        except Exception as exc:
            logger.debug("Google Drive connectivity check failed: %s", exc)
            return False

    async def _get_folder_id(self, folder_path: str) -> str | None:
        """Get folder ID by path, creating folders if needed."""
        folder_path = self._normalize_folder_path(folder_path)
        if folder_path in self._folder_cache:
            return self._folder_cache[folder_path]

        # Root folder
        if folder_path in ("/", ""):
            return "root"

        # Split path and traverse/create
        parts = folder_path.strip("/").split("/")
        parent_id = "root"
        current_path = ""

        async with httpx.AsyncClient() as client:
            for part in parts:
                current_path = f"{current_path}/{part}"

                # Check cache
                if current_path in self._folder_cache:
                    parent_id = self._folder_cache[current_path]
                    continue

                # Search for folder
                escaped_name = self._escape_drive_query_value(part)
                query = (
                    f"name='{escaped_name}' and '{parent_id}' in parents "
                    f"and mimeType='application/vnd.google-apps.folder' and trashed=false"
                )
                response = await client.get(
                    f"{self.BASE_URL}/files",
                    headers=self._headers(),
                    params={"q": query, "fields": "files(id,name)"},
                    timeout=10.0,
                )

                if response.status_code in (401, 403):
                    raise StorageAuthError(
                        f"Google Drive session expired or lacks permission (HTTP {response.status_code})"
                    )
                if response.status_code == 200:
                    files = response.json().get("files", [])
                    if files:
                        parent_id = files[0]["id"]
                        self._folder_cache[current_path] = parent_id
                    else:
                        # Create folder
                        create_response = await client.post(
                            f"{self.BASE_URL}/files",
                            headers={**self._headers(), "Content-Type": "application/json"},
                            json={
                                "name": part,
                                "mimeType": "application/vnd.google-apps.folder",
                                "parents": [parent_id],
                            },
                            timeout=10.0,
                        )
                        if create_response.status_code in (200, 201):
                            parent_id = create_response.json()["id"]
                            self._folder_cache[current_path] = parent_id
                        elif create_response.status_code == 409:
                            # 409 = folder already exists (keys in use), which is fine
                            # Search again to get the existing folder ID
                            search_response = await client.get(
                                f"{self.BASE_URL}/files",
                                headers=self._headers(),
                                params={"q": query, "fields": "files(id,name)"},
                                timeout=10.0,
                            )
                            if search_response.status_code == 200:
                                existing_files = search_response.json().get("files", [])
                                if existing_files:
                                    parent_id = existing_files[0]["id"]
                                    self._folder_cache[current_path] = parent_id
                                else:
                                    return None
                            else:
                                return None
                        else:
                            return None
                else:
                    return None

        return parent_id

    async def upload_file(
        self,
        file_content: bytes,
        destination_path: str,
        filename: str,
        mime_type: str | None = None,
    ) -> StorageFile:
        """Upload file to Google Drive. Updates existing file if it already exists."""
        destination_path = self._normalize_folder_path(destination_path)
        folder_id = await self._get_folder_id(destination_path)
        if not folder_id:
            raise Exception(f"Could not access folder: {destination_path}")

        mime_type = mime_type or "application/octet-stream"

        async with httpx.AsyncClient() as client:
            # First, check if file already exists in this folder
            escaped_filename = self._escape_drive_query_value(filename)
            query = f"name='{escaped_filename}' and '{folder_id}' in parents and trashed=false"
            search_response = await client.get(
                f"{self.BASE_URL}/files",
                headers=self._headers(),
                params={"q": query, "fields": "files(id,name)"},
                timeout=10.0,
            )

            if search_response.status_code in (401, 403):
                raise StorageAuthError(
                    f"Google Drive session expired or lacks permission (HTTP {search_response.status_code})"
                )

            existing_file_id = None
            if search_response.status_code == 200:
                files = search_response.json().get("files", [])
                if files:
                    existing_file_id = files[0]["id"]

            # Simple upload for files < 5MB
            if len(file_content) < 5 * 1024 * 1024:
                if existing_file_id:
                    # UPDATE existing file
                    response = await client.patch(
                        f"{self.UPLOAD_URL}/files/{existing_file_id}",
                        headers={
                            "Authorization": f"Bearer {self.access_token}",
                            "Content-Type": mime_type,
                        },
                        params={"uploadType": "media"},
                        content=file_content,
                        timeout=60.0,
                    )
                    if response.status_code in (200, 201):
                        return StorageFile(
                            id=existing_file_id,
                            name=filename,
                            path=f"{destination_path}/{filename}",
                            size=len(file_content),
                            mime_type=mime_type,
                            modified_at=utc_now(),
                        )
                else:
                    # CREATE new file using multipart upload so name + parent are set
                    # atomically in a single request — no separate PATCH needed.
                    metadata = json.dumps(
                        {
                            "name": filename,
                            "parents": [folder_id],
                        }
                    ).encode()

                    boundary = "semptify_boundary_" + secrets.token_hex(8)
                    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").encode()
                    body += metadata
                    body += f"\r\n--{boundary}\r\n".encode()
                    body += f"Content-Type: {mime_type}\r\n\r\n".encode()
                    body += file_content
                    body += f"\r\n--{boundary}--".encode()

                    response = await client.post(
                        f"{self.UPLOAD_URL}/files",
                        headers={
                            "Authorization": f"Bearer {self.access_token}",
                            "Content-Type": f"multipart/related; boundary={boundary}",
                        },
                        params={"uploadType": "multipart"},
                        content=body,
                        timeout=60.0,
                    )

                    if response.status_code in (200, 201):
                        file_data = response.json()
                        # Confirm the file is findable at the expected path before
                        # returning success.  This makes upload_file() atomic from
                        # the vault manager's perspective: success means the file
                        # can immediately be resolved via download_file().
                        escaped_filename = self._escape_drive_query_value(filename)
                        confirm_query = f"name='{escaped_filename}' and '{folder_id}' in parents and trashed=false"
                        confirm_resp = await client.get(
                            f"{self.BASE_URL}/files",
                            headers=self._headers(),
                            params={"q": confirm_query, "fields": "files(id)"},
                            timeout=10.0,
                        )
                        if confirm_resp.status_code != 200 or not confirm_resp.json().get("files"):
                            raise Exception(
                                f"Upload confirmed by Drive but file '{filename}' "
                                f"is not resolvable at '{destination_path}'. "
                                f"Vault write cannot be verified."
                            )

                        return StorageFile(
                            id=file_data["id"],
                            name=filename,
                            path=f"{destination_path}/{filename}",
                            size=len(file_content),
                            mime_type=mime_type,
                            modified_at=utc_now(),
                        )

        raise Exception("Upload failed")

    async def download_file(self, file_path: str) -> bytes:
        """Download file from Google Drive."""
        # Support direct file-id downloads using the "id:<file_id>" convention.
        if file_path.startswith(FILE_ID_REFERENCE_PREFIX):
            file_id = file_path.split(":", 1)[1]
            async with httpx.AsyncClient() as client:
                download_response = await client.get(
                    f"{self.BASE_URL}/files/{file_id}",
                    headers=self._headers(),
                    params={"alt": "media"},
                    timeout=60.0,
                )
                if download_response.status_code == 200:
                    return download_response.content
                raise Exception(f"File not found by id: {file_id} (HTTP {download_response.status_code})")

        file_path = self._normalize_file_path(file_path)
        folder_path = "/".join(file_path.split("/")[:-1])
        filename = file_path.split("/")[-1]

        folder_id = await self._get_folder_id(folder_path) if folder_path else "root"
        if not folder_id:
            raise Exception(f"Folder not found for download: {folder_path}")

        async with httpx.AsyncClient() as client:
            # Search for file
            escaped_filename = self._escape_drive_query_value(filename)
            query = f"name='{escaped_filename}' and '{folder_id}' in parents and trashed=false"
            response = await client.get(
                f"{self.BASE_URL}/files",
                headers=self._headers(),
                params={"q": query, "fields": "files(id)"},
                timeout=10.0,
            )

            if response.status_code == 200:
                files = response.json().get("files", [])
                if files:
                    file_id = files[0]["id"]
                    # Download
                    download_response = await client.get(
                        f"{self.BASE_URL}/files/{file_id}",
                        headers=self._headers(),
                        params={"alt": "media"},
                        timeout=60.0,
                    )
                    if download_response.status_code == 200:
                        return download_response.content

        raise Exception(f"File not found: {file_path}")

    async def delete_file(self, file_path: str) -> bool:
        """Delete file from Google Drive."""
        file_path = self._normalize_file_path(file_path)
        folder_path = "/".join(file_path.split("/")[:-1])
        filename = file_path.split("/")[-1]

        folder_id = await self._get_folder_id(folder_path) if folder_path else "root"
        if not folder_id:
            return False

        async with httpx.AsyncClient() as client:
            escaped_filename = self._escape_drive_query_value(filename)
            query = f"name='{escaped_filename}' and '{folder_id}' in parents and trashed=false"
            response = await client.get(
                f"{self.BASE_URL}/files",
                headers=self._headers(),
                params={"q": query, "fields": "files(id)"},
                timeout=10.0,
            )

            if response.status_code == 200:
                files = response.json().get("files", [])
                if files:
                    file_id = files[0]["id"]
                    delete_response = await client.delete(
                        f"{self.BASE_URL}/files/{file_id}",
                        headers=self._headers(),
                        timeout=10.0,
                    )
                    return delete_response.status_code == 204

        return False

    async def list_files(
        self,
        folder_path: str = "/",
        recursive: bool = False,
    ) -> list[StorageFile]:
        """List files in a Google Drive folder."""
        folder_path = self._normalize_folder_path(folder_path)
        folder_id = await self._get_folder_id(folder_path)
        if not folder_id:
            return []

        files = []

        async with httpx.AsyncClient() as client:
            query = f"'{folder_id}' in parents and trashed=false"
            response = await client.get(
                f"{self.BASE_URL}/files",
                headers=self._headers(),
                params={
                    "q": query,
                    "fields": "files(id,name,mimeType,size,modifiedTime)",
                },
                timeout=10.0,
            )

            if response.status_code == 200:
                for item in response.json().get("files", []):
                    is_folder = item["mimeType"] == "application/vnd.google-apps.folder"
                    files.append(
                        StorageFile(
                            id=item["id"],
                            name=item["name"],
                            path=f"{folder_path}/{item['name']}",
                            size=int(item.get("size", 0)),
                            mime_type=item["mimeType"],
                            modified_at=datetime.fromisoformat(item.get("modifiedTime", "").replace("Z", "+00:00"))
                            if item.get("modifiedTime")
                            else utc_now(),
                            is_folder=is_folder,
                        )
                    )

                    # Recursive listing
                    if recursive and is_folder:
                        sub_files = await self.list_files(f"{folder_path}/{item['name']}", recursive=True)
                        files.extend(sub_files)

        return files

    async def file_exists(self, file_path: str) -> bool:
        """Check if file exists in Google Drive."""
        try:
            file_path = self._normalize_file_path(file_path)
            folder_path = "/".join(file_path.split("/")[:-1])
            filename = file_path.split("/")[-1]

            folder_id = await self._get_folder_id(folder_path) if folder_path else "root"
            if not folder_id:
                return False

            async with httpx.AsyncClient() as client:
                escaped_filename = self._escape_drive_query_value(filename)
                query = f"name='{escaped_filename}' and '{folder_id}' in parents and trashed=false"
                response = await client.get(
                    f"{self.BASE_URL}/files",
                    headers=self._headers(),
                    params={"q": query, "fields": "files(id)"},
                    timeout=10.0,
                )

                if response.status_code == 200:
                    files = response.json().get("files", [])
                    return len(files) > 0
        except Exception as exc:
            logger.debug("Google Drive file_exists check failed for %s: %s", file_path, exc)

        return False

    async def create_folder(self, folder_path: str) -> bool:
        """Create folder in Google Drive."""
        folder_id = await self._get_folder_id(folder_path)
        return folder_id is not None
