"""Google Play Developer API client."""

from __future__ import annotations

import base64
import json
import math
import os
import random
import re
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from play_store_mcp.models import (
    AcquisitionFunnelResult,
    AcquisitionFunnelStage,
    AppDetails,
    AppDetailsInfo,
    AppDetailsUpdateResult,
    AppInfo,
    BasePlanActionResult,
    BatchDeploymentResult,
    BundleInfo,
    ConsoleInstallStats,
    ConsoleStatsResult,
    ConvertRegionPricesResult,
    CountryAvailability,
    CountryAvailabilityUpdateResult,
    CustomStoreListingSummary,
    CustomStoreListingsResult,
    DailyStatPoint,
    DeobfuscationFileResult,
    DeploymentResult,
    ExpansionFile,
    ExperimentReportRaw,
    ExperimentReportVariant,
    GeneratedApkInfo,
    GrantInfo,
    ImageInfo,
    ImageSetResult,
    ImageUploadResult,
    InAppProduct,
    InAppProductUpsertResult,
    Listing,
    ListingBatchUpdateResult,
    ListingDeleteResult,
    ListingUpdateResult,
    Order,
    ProductPurchase,
    ProductPurchaseOperationResult,
    RefundResult,
    RegionPrice,
    Release,
    Review,
    ReviewReplyResult,
    SearchTermResult,
    SearchTermsStats,
    StoreListingExperimentSummary,
    StoreListingExperimentsResult,
    SubscriptionDeferResult,
    SubscriptionDetails,
    SubscriptionProduct,
    SubscriptionPurchase,
    SubscriptionPurchaseV2,
    SubscriptionUpsertResult,
    TesterInfo,
    TrackInfo,
    UserInfo,
    UserOperationResult,
    ValidationError,
    VitalsMetric,
    VitalsOverview,
    VoidedPurchase,
)

if TYPE_CHECKING:
    from googleapiclient._apis.androidpublisher.v3 import AndroidPublisherResource

logger = structlog.get_logger(__name__)

# Play Console 多账号槽位（URL 里的 /u/N/）：浏览器登录了多个 Google 账号时，内部 RPC 要带对应的 X-Goog-AuthUser。
# 默认 0；Tripo 所在账号是 u/1，用 GPCLI_AUTH_USER=1。
_CONSOLE_AUTH_USER = os.environ.get("GPCLI_AUTH_USER", "0")

# API scopes required for Play Developer API
SCOPES = ["https://www.googleapis.com/auth/androidpublisher"]

# Scope for Play Developer Reporting API (vitals/crash/ANR data)
REPORTING_SCOPES = ["https://www.googleapis.com/auth/playdeveloperreporting"]

# Retry configuration
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0  # seconds
MAX_BACKOFF = 32.0  # seconds


class _ProtoRawChunk(bytes):
    """Length-delimited protobuf value that was neither printable text nor a
    decodable message. Parsers that know a subtree holds only messages and
    strings treat it as a damaged payload."""


class PlayStoreClientError(Exception):
    """Base exception for Play Store client errors.

    ``status`` is the HTTP status when the failure came from an HTTP response.
    Callers that only pass a message keep ``status is None``.
    """

    def __init__(self, *args: Any, status: int | None = None) -> None:
        super().__init__(*args)
        self.status = status


def retry_with_backoff(func):  # type: ignore[no-untyped-def]
    """Decorator to retry API calls with exponential backoff.

    Retries on transient errors (500, 503) and rate limit errors (429).
    """

    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        retries = 0
        backoff = INITIAL_BACKOFF

        while retries < MAX_RETRIES:
            try:
                return func(*args, **kwargs)
            except HttpError as e:
                # Retry on server errors and rate limits
                if e.resp.status in (429, 500, 503):
                    retries += 1
                    if retries >= MAX_RETRIES:
                        raise

                    # Add jitter to prevent thundering herd
                    sleep_time = backoff * (0.5 + random.random())  # noqa: S311
                    logger.warning(
                        "API error, retrying",
                        status=e.resp.status,
                        retry=retries,
                        sleep=sleep_time,
                    )
                    time.sleep(sleep_time)
                    backoff = min(backoff * 2, MAX_BACKOFF)
                else:
                    raise
            except Exception:
                raise

        return func(*args, **kwargs)

    return wrapper


class PlayStoreClient:
    """Client for interacting with Google Play Developer API."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
        application_name: str = "Play Store MCP Server",
    ) -> None:
        """Initialize the Play Store client.

        Args:
            credentials_path: Path to service account JSON key.
                             Defaults to GOOGLE_APPLICATION_CREDENTIALS env var.
            credentials_json: JSON string or dictionary with service account credentials.
                             Defaults to GOOGLE_PLAY_STORE_CREDENTIALS env var.
            application_name: Application name for API requests.
        """
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._application_name = application_name
        self._service: AndroidPublisherResource | None = None
        self._reporting_service: Any | None = None
        self._logger = logger.bind(component="PlayStoreClient")

    # =========================================================================
    # Validation Helpers
    # =========================================================================

    def validate_package_name(self, package_name: str) -> list[ValidationError]:
        """Validate package name format.

        Args:
            package_name: Package name to validate.

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationError] = []

        if not package_name:
            errors.append(
                ValidationError(
                    field="package_name",
                    message="Package name cannot be empty",
                    value=package_name,
                )
            )
            return errors

        # Check format: must contain at least one dot
        if "." not in package_name:
            errors.append(
                ValidationError(
                    field="package_name",
                    message="Package name must contain at least one dot (e.g., com.example.app)",
                    value=package_name,
                )
            )

        # Check for invalid characters
        if not re.match(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$", package_name):
            errors.append(
                ValidationError(
                    field="package_name",
                    message="Package name must start with lowercase letter and contain only lowercase letters, numbers, underscores, and dots",
                    value=package_name,
                )
            )

        return errors

    def validate_track(self, track: str) -> list[ValidationError]:
        """Validate track name.

        Args:
            track: Track name to validate.

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationError] = []
        valid_tracks = ["internal", "alpha", "beta", "production"]

        if track not in valid_tracks:
            errors.append(
                ValidationError(
                    field="track",
                    message=f"Track must be one of: {', '.join(valid_tracks)}",
                    value=track,
                )
            )

        return errors

    def validate_listing_text(
        self,
        title: str | None = None,
        short_description: str | None = None,
        full_description: str | None = None,
    ) -> list[ValidationError]:
        """Validate store listing text lengths.

        Args:
            title: App title (max 30 chars).
            short_description: Short description (max 80 chars).
            full_description: Full description (max 4000 chars).

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationError] = []

        if title and len(title) > 30:
            errors.append(
                ValidationError(
                    field="title",
                    message="Title must be 30 characters or less",
                    value=f"{len(title)} characters",
                )
            )

        if short_description and len(short_description) > 80:
            errors.append(
                ValidationError(
                    field="short_description",
                    message="Short description must be 80 characters or less",
                    value=f"{len(short_description)} characters",
                )
            )

        if full_description and len(full_description) > 4000:
            errors.append(
                ValidationError(
                    field="full_description",
                    message="Full description must be 4000 characters or less",
                    value=f"{len(full_description)} characters",
                )
            )

        return errors

    @retry_with_backoff
    def _get_service(self) -> AndroidPublisherResource:
        """Get or create the API service instance."""
        if self._service is not None:
            return self._service

        self._logger.info("Initializing Google Play Developer API client")

        try:
            credentials = None

            # Try credentials_json first (from string or dict)
            if self._credentials_json:
                if isinstance(self._credentials_json, str):
                    try:
                        # Check if it's actually JSON or a path to a file
                        if self._credentials_json.strip().startswith("{"):
                            creds_info = json.loads(self._credentials_json)
                            credentials = service_account.Credentials.from_service_account_info(
                                creds_info, scopes=SCOPES
                            )
                        elif Path(self._credentials_json).exists():
                            credentials = service_account.Credentials.from_service_account_file(
                                self._credentials_json, scopes=SCOPES
                            )
                    except json.JSONDecodeError:
                        # If it's not JSON, maybe it's a path that doesn't exist?
                        pass

                elif isinstance(self._credentials_json, dict):
                    credentials = service_account.Credentials.from_service_account_info(
                        self._credentials_json, scopes=SCOPES
                    )

            # Fall back to credentials_path
            if not credentials and self._credentials_path:
                creds_path = Path(self._credentials_path)
                if creds_path.exists():
                    credentials = service_account.Credentials.from_service_account_file(
                        str(creds_path), scopes=SCOPES
                    )

            if not credentials:
                raise PlayStoreClientError(
                    "No valid credentials found. Set GOOGLE_APPLICATION_CREDENTIALS (path) "
                    "or GOOGLE_PLAY_STORE_CREDENTIALS (JSON or path)."
                )

            self._service = build(
                "androidpublisher",
                "v3",
                credentials=credentials,
                cache_discovery=False,
            )
            self._logger.info("API client initialized successfully")
            return self._service  # type: ignore[return-value]
        except Exception as e:
            if isinstance(e, PlayStoreClientError):
                raise
            self._logger.exception("Failed to initialize API client", error=str(e))
            raise PlayStoreClientError(f"Failed to initialize API client: {e}") from e

    def _get_reporting_service(self) -> Any:
        """Get or create the Play Developer Reporting API service instance."""
        if self._reporting_service is not None:
            return self._reporting_service

        self._logger.info("Initializing Play Developer Reporting API client")

        try:
            credentials = None

            if self._credentials_json:
                if isinstance(self._credentials_json, str):
                    if self._credentials_json.strip().startswith("{"):
                        creds_info = json.loads(self._credentials_json)
                        credentials = service_account.Credentials.from_service_account_info(
                            creds_info, scopes=REPORTING_SCOPES
                        )
                    elif Path(self._credentials_json).exists():
                        credentials = service_account.Credentials.from_service_account_file(
                            self._credentials_json, scopes=REPORTING_SCOPES
                        )
                elif isinstance(self._credentials_json, dict):
                    credentials = service_account.Credentials.from_service_account_info(
                        self._credentials_json, scopes=REPORTING_SCOPES
                    )

            if not credentials and self._credentials_path:
                creds_path = Path(self._credentials_path)
                if creds_path.exists():
                    credentials = service_account.Credentials.from_service_account_file(
                        str(creds_path), scopes=REPORTING_SCOPES
                    )

            if not credentials:
                raise PlayStoreClientError(
                    "No valid credentials found for Reporting API. "
                    "Set GOOGLE_PLAY_STORE_CREDENTIALS (JSON or path)."
                )

            self._reporting_service = build(
                "playdeveloperreporting",
                "v1beta1",
                credentials=credentials,
                cache_discovery=False,
            )
            self._logger.info("Reporting API client initialized successfully")
            return self._reporting_service
        except Exception as e:
            if isinstance(e, PlayStoreClientError):
                raise
            self._logger.exception("Failed to initialize Reporting API client", error=str(e))
            raise PlayStoreClientError(f"Failed to initialize Reporting API client: {e}") from e

    def _create_edit(self, package_name: str) -> str:
        """Create a new edit for the package.

        Args:
            package_name: App package name.

        Returns:
            Edit ID.
        """
        service = self._get_service()
        result = service.edits().insert(packageName=package_name, body={}).execute()
        edit_id: str = result["id"]
        self._logger.debug("Created edit", package_name=package_name, edit_id=edit_id)
        return edit_id

    def _commit_edit(self, package_name: str, edit_id: str) -> None:
        """Commit an edit.

        Args:
            package_name: App package name.
            edit_id: Edit ID to commit.
        """
        service = self._get_service()
        service.edits().commit(packageName=package_name, editId=edit_id).execute()
        self._logger.debug("Committed edit", package_name=package_name, edit_id=edit_id)

    def _delete_edit(self, package_name: str, edit_id: str) -> None:
        """Delete an edit without committing.

        Args:
            package_name: App package name.
            edit_id: Edit ID to delete.
        """
        service = self._get_service()
        try:
            service.edits().delete(packageName=package_name, editId=edit_id).execute()
            self._logger.debug("Deleted edit", package_name=package_name, edit_id=edit_id)
        except HttpError:
            # Edit may have already been committed or expired
            pass

    # =========================================================================
    # Publishing API
    # =========================================================================

    def get_releases(self, package_name: str) -> list[TrackInfo]:
        """Get release information for all tracks.

        Args:
            package_name: App package name.

        Returns:
            List of track information with releases.
        """
        self._logger.info("Fetching releases", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits().tracks().list(packageName=package_name, editId=edit_id).execute()
            )

            tracks: list[TrackInfo] = []
            for track_data in result.get("tracks", []):
                releases: list[Release] = []
                for release_data in track_data.get("releases", []):
                    # Extract release notes
                    release_notes: dict[str, str] = {}
                    for note in release_data.get("releaseNotes", []):
                        release_notes[note.get("language", "en-US")] = note.get("text", "")

                    releases.append(
                        Release(
                            package_name=package_name,
                            track=track_data.get("track", "unknown"),
                            status=release_data.get("status", "unknown"),
                            version_codes=[int(vc) for vc in release_data.get("versionCodes", [])],
                            version_name=release_data.get("name"),
                            rollout_percentage=(release_data.get("userFraction", 1.0) * 100),
                            release_notes=release_notes,
                        )
                    )

                tracks.append(
                    TrackInfo(
                        track=track_data.get("track", "unknown"),
                        releases=releases,
                    )
                )

            return tracks
        finally:
            self._delete_edit(package_name, edit_id)

    def deploy_app(
        self,
        package_name: str,
        track: str,
        file_path: str,
        release_notes: str | dict[str, str] | None = None,
        release_notes_language: str = "en-US",
        rollout_percentage: float = 100.0,
    ) -> DeploymentResult:
        """Deploy an APK or AAB to a track.

        Args:
            package_name: App package name.
            track: Target track (internal, alpha, beta, production).
            file_path: Path to APK or AAB file.
            release_notes: Release notes text (string for single language) or
                          dict mapping language codes to release notes for multiple languages.
            release_notes_language: Language code for release notes (used only if release_notes is a string).
            rollout_percentage: Rollout percentage (0-100).

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Deploying app",
            package_name=package_name,
            track=track,
            file_path=file_path,
            rollout_percentage=rollout_percentage,
        )

        file_path_obj = Path(file_path)
        if not file_path_obj.exists():
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                message=f"File not found: {file_path}",
                error="FileNotFoundError",
            )

        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Determine content type and upload method
            is_bundle = file_path.endswith(".aab")
            content_type = (
                "application/octet-stream"
                if is_bundle
                else "application/vnd.android.package-archive"
            )

            media = MediaFileUpload(file_path, mimetype=content_type, resumable=True)

            if is_bundle:
                upload_response = (
                    service.edits()
                    .bundles()
                    .upload(packageName=package_name, editId=edit_id, media_body=media)
                    .execute()
                )
            else:
                upload_response = (
                    service.edits()
                    .apks()
                    .upload(packageName=package_name, editId=edit_id, media_body=media)
                    .execute()
                )

            uploaded_version_code = int(upload_response.get("versionCode", 0))
            self._logger.info("Upload complete", version_code=uploaded_version_code)

            # Build release
            release_body: dict[str, Any] = {
                "versionCodes": [str(uploaded_version_code)],
            }

            if rollout_percentage < 100:
                release_body["status"] = "inProgress"
                release_body["userFraction"] = rollout_percentage / 100.0
            else:
                release_body["status"] = "completed"

            # Handle release notes - support both string and dict formats
            if release_notes:
                if isinstance(release_notes, dict):
                    # Multi-language release notes
                    release_body["releaseNotes"] = [
                        {"language": lang, "text": text} for lang, text in release_notes.items()
                    ]
                else:
                    # Single language release notes
                    release_body["releaseNotes"] = [
                        {"language": release_notes_language, "text": release_notes}
                    ]

            # Update track
            track_body = {"releases": [release_body]}
            service.edits().tracks().update(
                packageName=package_name,
                editId=edit_id,
                track=track,
                body=track_body,
            ).execute()

            # Commit
            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=uploaded_version_code,
                message=f"Successfully deployed version {uploaded_version_code} to {track}",
            )

        except HttpError as e:
            self._logger.exception("Deployment failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                message=f"Deployment failed: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Deployment failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                message=f"Deployment failed: {e}",
                error=str(e),
            )

    def promote_release(
        self,
        package_name: str,
        from_track: str,
        to_track: str,
        version_code: int,
        rollout_percentage: float = 100.0,
    ) -> DeploymentResult:
        """Promote a release from one track to another.

        Args:
            package_name: App package name.
            from_track: Source track.
            to_track: Destination track.
            version_code: Version code to promote.
            rollout_percentage: Rollout percentage for the target track.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Promoting release",
            package_name=package_name,
            from_track=from_track,
            to_track=to_track,
            version_code=version_code,
        )

        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get source track info
            source_track = (
                service.edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=from_track)
                .execute()
            )

            # Find the release with matching version code
            source_release = None
            for release in source_track.get("releases", []):
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    source_release = release
                    break

            if not source_release:
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=to_track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {from_track}",
                    error="VersionNotFound",
                )

            # Create new release for target track
            new_release: dict[str, Any] = {
                "versionCodes": [str(version_code)],
                "releaseNotes": source_release.get("releaseNotes", []),
            }

            if rollout_percentage < 100:
                new_release["status"] = "inProgress"
                new_release["userFraction"] = rollout_percentage / 100.0
            else:
                new_release["status"] = "completed"

            # Update target track
            service.edits().tracks().update(
                packageName=package_name,
                editId=edit_id,
                track=to_track,
                body={"releases": [new_release]},
            ).execute()

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
                message=f"Successfully promoted version {version_code} from {from_track} to {to_track}",
            )

        except HttpError as e:
            self._logger.exception("Promotion failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
                message=f"Promotion failed: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Promotion failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
                message=f"Promotion failed: {e}",
                error=str(e),
            )

    def halt_release(self, package_name: str, track: str, version_code: int) -> DeploymentResult:
        """Halt a staged rollout.

        Args:
            package_name: App package name.
            track: Track with the release to halt.
            version_code: Version code to halt.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Halting release",
            package_name=package_name,
            track=track,
            version_code=version_code,
        )

        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get current track info
            current_track = (
                service.edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=track)
                .execute()
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            updated = False
            for release in releases:
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    release["status"] = "halted"
                    updated = True
                    break

            if not updated:
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {track}",
                    error="VersionNotFound",
                )

            # Update track
            service.edits().tracks().update(
                packageName=package_name,
                editId=edit_id,
                track=track,
                body={"releases": releases},
            ).execute()

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Successfully halted version {version_code} on {track}",
            )

        except HttpError as e:
            self._logger.exception("Halt failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Halt failed: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Halt failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Halt failed: {e}",
                error=str(e),
            )

    def update_rollout(
        self,
        package_name: str,
        track: str,
        version_code: int,
        rollout_percentage: float,
    ) -> DeploymentResult:
        """Update the rollout percentage for a staged release.

        Args:
            package_name: App package name.
            track: Track with the staged release.
            version_code: Version code to update.
            rollout_percentage: New rollout percentage (0-100).

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Updating rollout",
            package_name=package_name,
            track=track,
            version_code=version_code,
            rollout_percentage=rollout_percentage,
        )

        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get current track info
            current_track = (
                service.edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=track)
                .execute()
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            updated = False
            for release in releases:
                version_codes = [int(vc) for vc in release.get("versionCodes", [])]
                if version_code in version_codes:
                    if rollout_percentage >= 100:
                        release["status"] = "completed"
                        release.pop("userFraction", None)
                    else:
                        release["status"] = "inProgress"
                        release["userFraction"] = rollout_percentage / 100.0
                    updated = True
                    break

            if not updated:
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {track}",
                    error="VersionNotFound",
                )

            # Update track
            service.edits().tracks().update(
                packageName=package_name,
                editId=edit_id,
                track=track,
                body={"releases": releases},
            ).execute()

            self._commit_edit(package_name, edit_id)

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Successfully updated rollout to {rollout_percentage}% for version {version_code}",
            )

        except HttpError as e:
            self._logger.exception("Rollout update failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Rollout update failed: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Rollout update failed", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Rollout update failed: {e}",
                error=str(e),
            )

    def list_apps(self) -> list[AppInfo]:
        """List all apps in the developer account.

        Note: This attempts to discover apps by checking recent edits.
        The Play Developer API doesn't have a direct "list all apps" endpoint,
        so this may not return all apps in the account.

        Returns:
            List of app info discovered from recent activity.
        """
        self._logger.info("Attempting to discover apps from account activity")

        # The Play Developer API doesn't have a list apps endpoint
        # We can only work with apps we know the package name for
        # Return empty list with informative message
        self._logger.warning(
            "Play Developer API requires package names upfront. "
            "Use get_app_details with known package names instead."
        )
        return []

    def get_app_details(self, package_name: str, language: str = "en-US") -> AppDetails:
        """Get app details.

        Args:
            package_name: App package name.
            language: Language code for localized content.

        Returns:
            App details.
        """
        self._logger.info("Fetching app details", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get app details
            details = (
                service.edits().details().get(packageName=package_name, editId=edit_id).execute()
            )

            # Get listings for the specified language
            try:
                listing = (
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                    .execute()
                )
            except HttpError:
                listing = {}

            return AppDetails(
                package_name=package_name,
                title=listing.get("title"),
                short_description=listing.get("shortDescription"),
                full_description=listing.get("fullDescription"),
                default_language=details.get("defaultLanguage"),
                developer_name=None,
                developer_email=details.get("contactEmail"),
                developer_website=details.get("contactWebsite"),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Reviews API
    # =========================================================================

    def get_reviews(
        self,
        package_name: str,
        max_results: int = 100,
        start_index: int = 0,
        translation_language: str | None = None,
    ) -> list[Review]:
        """Get app reviews.

        Args:
            package_name: App package name.
            max_results: Maximum number of reviews to return.
            start_index: Starting index for pagination.
            translation_language: Language to translate reviews to.

        Returns:
            List of reviews.
        """
        self._logger.info(
            "Fetching reviews",
            package_name=package_name,
            max_results=max_results,
        )
        service = self._get_service()

        try:
            request = service.reviews().list(
                packageName=package_name,
                maxResults=max_results,
                startIndex=start_index,
            )
            if translation_language:
                request = service.reviews().list(
                    packageName=package_name,
                    maxResults=max_results,
                    startIndex=start_index,
                    translationLanguage=translation_language,
                )

            result = request.execute()

            reviews: list[Review] = []
            for review_data in result.get("reviews", []):
                # Get most recent comment
                comments = review_data.get("comments", [])
                user_comment = None
                dev_comment = None

                for comment in comments:
                    if "userComment" in comment:
                        user_comment = comment["userComment"]
                    if "developerComment" in comment:
                        dev_comment = comment["developerComment"]

                if user_comment:
                    reviews.append(
                        Review(
                            review_id=review_data.get("reviewId", ""),
                            author_name=review_data.get("authorName", "Anonymous"),
                            star_rating=user_comment.get("starRating", 0),
                            comment=user_comment.get("text", ""),
                            language=user_comment.get("reviewerLanguage", "en"),
                            device=user_comment.get("device"),
                            android_version=str(user_comment["androidOsVersion"]) if user_comment.get("androidOsVersion") is not None else None,
                            app_version_code=user_comment.get("appVersionCode"),
                            app_version_name=user_comment.get("appVersionName"),
                            developer_reply=dev_comment.get("text") if dev_comment else None,
                        )
                    )

            return reviews

        except HttpError as e:
            self._logger.exception("Failed to fetch reviews", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch reviews: {e.reason}") from e

    def reply_to_review(
        self,
        package_name: str,
        review_id: str,
        reply_text: str,
    ) -> ReviewReplyResult:
        """Reply to a review.

        Args:
            package_name: App package name.
            review_id: Review ID to reply to.
            reply_text: Reply text.

        Returns:
            Reply result.
        """
        self._logger.info(
            "Replying to review",
            package_name=package_name,
            review_id=review_id,
        )
        service = self._get_service()

        try:
            service.reviews().reply(
                packageName=package_name,
                reviewId=review_id,
                body={"replyText": reply_text},
            ).execute()

            return ReviewReplyResult(
                success=True,
                review_id=review_id,
                message="Reply posted successfully",
            )

        except HttpError as e:
            self._logger.exception("Failed to reply to review", error=str(e))
            return ReviewReplyResult(
                success=False,
                review_id=review_id,
                message=f"Failed to reply: {e.reason}",
                error=str(e),
            )

    # =========================================================================
    # Subscriptions API
    # =========================================================================

    def list_subscriptions(self, package_name: str) -> list[SubscriptionProduct]:
        """List subscription products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of subscription products.
        """
        self._logger.info("Listing subscriptions", package_name=package_name)
        service = self._get_service()

        try:
            result = service.monetization().subscriptions().list(packageName=package_name).execute()

            subscriptions = [
                SubscriptionProduct(
                    product_id=sub_data.get("productId", ""),
                    package_name=package_name,
                    base_plans=sub_data.get("basePlans", []),
                )
                for sub_data in result.get("subscriptions", [])
            ]

            return subscriptions

        except HttpError as e:
            self._logger.exception("Failed to list subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to list subscriptions: {e.reason}") from e

    def get_subscription(self, package_name: str, product_id: str) -> SubscriptionDetails:
        """Get a subscription product from the Monetization API."""
        self._logger.info("Getting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()
        try:
            data = service.monetization().subscriptions().get(
                packageName=package_name, productId=product_id
            ).execute()
            return SubscriptionDetails(
                product_id=data.get("productId", product_id),
                package_name=package_name,
                state=data.get("state"),
                listings=data.get("listings"),
                base_plans=data.get("basePlans"),
            )
        except HttpError as e:
            self._logger.exception("Failed to get subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription: {e.reason}") from e

    def create_subscription(
        self,
        package_name: str,
        product_id: str,
        default_language: str,
        title: str,
        description: str,
    ) -> SubscriptionUpsertResult:
        """Create a new subscription product via the Monetization API."""
        self._logger.info("Creating subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()
        body = {
            "productId": product_id,
            "listings": {
                default_language: {
                    "title": title,
                    "description": description,
                    "benefits": [],
                }
            },
        }
        try:
            service.monetization().subscriptions().create(
                packageName=package_name, productId=product_id, body=body
            ).execute()
            return SubscriptionUpsertResult(
                success=True, package_name=package_name, product_id=product_id,
                message=f"Created subscription '{product_id}' successfully.",
            )
        except HttpError as e:
            self._logger.exception("Failed to create subscription", error=str(e))
            return SubscriptionUpsertResult(
                success=False, package_name=package_name, product_id=product_id,
                message=f"Failed to create subscription: {e.reason}", error=str(e),
            )

    def update_subscription(
        self,
        package_name: str,
        product_id: str,
        title: str | None = None,
        description: str | None = None,
        default_language: str = "en-US",
    ) -> SubscriptionUpsertResult:
        """Update an existing subscription product."""
        self._logger.info("Updating subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()
        try:
            existing = service.monetization().subscriptions().get(
                packageName=package_name, productId=product_id
            ).execute()
            listings = existing.get("listings", {})
            listing = listings.get(default_language, {})
            if title:
                listing["title"] = title
            if description:
                listing["description"] = description
            listings[default_language] = listing
            existing["listings"] = listings
            service.monetization().subscriptions().patch(
                packageName=package_name, productId=product_id,
                body=existing, updateMask="listings",
            ).execute()
            return SubscriptionUpsertResult(
                success=True, package_name=package_name, product_id=product_id,
                message=f"Updated subscription '{product_id}' successfully.",
            )
        except HttpError as e:
            self._logger.exception("Failed to update subscription", error=str(e))
            return SubscriptionUpsertResult(
                success=False, package_name=package_name, product_id=product_id,
                message=f"Failed to update subscription: {e.reason}", error=str(e),
            )

    def delete_subscription(self, package_name: str, product_id: str) -> SubscriptionUpsertResult:
        """Delete a subscription product."""
        self._logger.info("Deleting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()
        try:
            service.monetization().subscriptions().delete(
                packageName=package_name, productId=product_id
            ).execute()
            return SubscriptionUpsertResult(
                success=True, package_name=package_name, product_id=product_id,
                message=f"Deleted subscription '{product_id}' successfully.",
            )
        except HttpError as e:
            self._logger.exception("Failed to delete subscription", error=str(e))
            return SubscriptionUpsertResult(
                success=False, package_name=package_name, product_id=product_id,
                message=f"Failed to delete subscription: {e.reason}", error=str(e),
            )

    def activate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> BasePlanActionResult:
        """Activate a base plan for a subscription."""
        self._logger.info("Activating base plan", package_name=package_name,
                          product_id=product_id, base_plan_id=base_plan_id)
        service = self._get_service()
        try:
            service.monetization().subscriptions().basePlans().activate(
                packageName=package_name, productId=product_id,
                basePlanId=base_plan_id, body={},
            ).execute()
            return BasePlanActionResult(
                success=True, package_name=package_name, product_id=product_id,
                base_plan_id=base_plan_id, action="activate",
                message=f"Activated base plan '{base_plan_id}' for '{product_id}'.",
            )
        except HttpError as e:
            self._logger.exception("Failed to activate base plan", error=str(e))
            return BasePlanActionResult(
                success=False, package_name=package_name, product_id=product_id,
                base_plan_id=base_plan_id, action="activate",
                message=f"Failed to activate base plan: {e.reason}", error=str(e),
            )

    def deactivate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> BasePlanActionResult:
        """Deactivate a base plan for a subscription."""
        self._logger.info("Deactivating base plan", package_name=package_name,
                          product_id=product_id, base_plan_id=base_plan_id)
        service = self._get_service()
        try:
            service.monetization().subscriptions().basePlans().deactivate(
                packageName=package_name, productId=product_id,
                basePlanId=base_plan_id, body={},
            ).execute()
            return BasePlanActionResult(
                success=True, package_name=package_name, product_id=product_id,
                base_plan_id=base_plan_id, action="deactivate",
                message=f"Deactivated base plan '{base_plan_id}' for '{product_id}'.",
            )
        except HttpError as e:
            self._logger.exception("Failed to deactivate base plan", error=str(e))
            return BasePlanActionResult(
                success=False, package_name=package_name, product_id=product_id,
                base_plan_id=base_plan_id, action="deactivate",
                message=f"Failed to deactivate base plan: {e.reason}", error=str(e),
            )

    def get_subscription_purchase(
        self,
        package_name: str,
        subscription_id: str,
        token: str,
    ) -> SubscriptionPurchase:
        """Get subscription purchase status.

        Args:
            package_name: App package name.
            subscription_id: Subscription product ID.
            token: Purchase token.

        Returns:
            Subscription purchase details.
        """
        self._logger.info(
            "Getting subscription status",
            package_name=package_name,
            subscription_id=subscription_id,
        )
        service = self._get_service()

        try:
            # Use v2 API for subscriptions
            result = (
                service.purchases()
                .subscriptionsv2()
                .get(packageName=package_name, token=token)
                .execute()
            )

            return SubscriptionPurchase(
                package_name=package_name,
                subscription_id=subscription_id,
                purchase_token=token,
                order_id=result.get("latestOrderId"),
                auto_renewing=result.get("subscriptionState") == "SUBSCRIPTION_STATE_ACTIVE",
            )

        except HttpError as e:
            self._logger.exception("Failed to get subscription status", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription status: {e.reason}") from e

    def list_voided_purchases(
        self,
        package_name: str,
        max_results: int = 100,
    ) -> list[VoidedPurchase]:
        """List voided purchases.

        Args:
            package_name: App package name.
            max_results: Maximum results to return.

        Returns:
            List of voided purchases.
        """
        self._logger.info("Listing voided purchases", package_name=package_name)
        service = self._get_service()

        try:
            result = (
                service.purchases()
                .voidedpurchases()
                .list(packageName=package_name, maxResults=max_results)
                .execute()
            )

            voided = [
                VoidedPurchase(
                    package_name=package_name,
                    purchase_token=purchase.get("purchaseToken", ""),
                    order_id=purchase.get("orderId"),
                    voided_reason=purchase.get("voidedReason"),
                    voided_source=purchase.get("voidedSource"),
                )
                for purchase in result.get("voidedPurchases", [])
            ]

            return voided

        except HttpError as e:
            self._logger.exception("Failed to list voided purchases", error=str(e))
            raise PlayStoreClientError(f"Failed to list voided purchases: {e.reason}") from e

    # =========================================================================
    # Batch Operations
    # =========================================================================

    def batch_deploy(
        self,
        package_name: str,
        file_path: str,
        tracks: list[str],
        release_notes: str | dict[str, str] | None = None,
        rollout_percentages: dict[str, float] | None = None,
    ) -> BatchDeploymentResult:
        """Deploy to multiple tracks in a single operation.

        Args:
            package_name: App package name.
            file_path: Path to APK or AAB file.
            tracks: List of tracks to deploy to (e.g., ["internal", "alpha"]).
            release_notes: Release notes (string or dict for multi-language).
            rollout_percentages: Optional dict mapping track to rollout percentage.

        Returns:
            Batch deployment result with individual results.
        """
        self._logger.info(
            "Starting batch deployment",
            package_name=package_name,
            tracks=tracks,
        )

        results: list[DeploymentResult] = []
        successful = 0
        failed = 0

        for track in tracks:
            rollout = 100.0
            if rollout_percentages and track in rollout_percentages:
                rollout = rollout_percentages[track]

            result = self.deploy_app(
                package_name=package_name,
                track=track,
                file_path=file_path,
                release_notes=release_notes,
                rollout_percentage=rollout,
            )

            results.append(result)
            if result.success:
                successful += 1
            else:
                failed += 1

        all_success = failed == 0
        message = f"Deployed to {successful}/{len(tracks)} tracks successfully"
        if failed > 0:
            message += f" ({failed} failed)"

        return BatchDeploymentResult(
            success=all_success,
            results=results,
            successful_count=successful,
            failed_count=failed,
            message=message,
        )

    # =========================================================================
    # Vitals API
    # =========================================================================

    def get_vitals_overview(self, package_name: str) -> VitalsOverview:
        """Get Android Vitals overview.

        Raises:
            PlayStoreClientError: Always - requires separate Play Developer Reporting API
                setup with additional scopes not supported by this MCP.
        """
        raise PlayStoreClientError(
            "get_vitals_overview requires the Play Developer Reporting API "
            "(playdeveloperreporting v1beta1), which is not yet implemented in this MCP. "
            "Use the Google Play Console UI or set up the Reporting API separately."
        )

    def get_vitals_metrics(
        self,
        package_name: str,
        metric_type: str = "crashRate",
    ) -> list[VitalsMetric]:
        """Get specific Android Vitals metrics.

        Raises:
            PlayStoreClientError: Always - requires separate Play Developer Reporting API
                setup with additional scopes not supported by this MCP.
        """
        raise PlayStoreClientError(
            "get_vitals_metrics requires the Play Developer Reporting API "
            "(playdeveloperreporting v1beta1), which is not yet implemented in this MCP. "
            "Use the Google Play Console UI or set up the Reporting API separately."
        )

    # =========================================================================
    # In-App Products API
    # =========================================================================

    def list_in_app_products(self, package_name: str) -> list[InAppProduct]:
        """List in-app products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of in-app products.
        """
        self._logger.info("Listing in-app products", package_name=package_name)
        service = self._get_service()

        try:
            result = service.inappproducts().list(packageName=package_name).execute()

            products: list[InAppProduct] = []
            for product_data in result.get("inappproduct", []):
                # Get default price if available
                default_price = None
                if "defaultPrice" in product_data:
                    default_price = product_data["defaultPrice"]

                # Get localized listings
                listings = product_data.get("listings", {})
                default_listing = listings.get(product_data.get("defaultLanguage", "en-US"), {})

                products.append(
                    InAppProduct(
                        sku=product_data.get("sku", ""),
                        package_name=package_name,
                        product_type=product_data.get("purchaseType", "managedProduct"),
                        status=product_data.get("status"),
                        default_language=product_data.get("defaultLanguage"),
                        title=default_listing.get("title"),
                        description=default_listing.get("description"),
                        default_price=default_price,
                    )
                )

            return products

        except HttpError as e:
            self._logger.exception("Failed to list in-app products", error=str(e))
            raise PlayStoreClientError(f"Failed to list in-app products: {e.reason}") from e

    def get_in_app_product(self, package_name: str, sku: str) -> InAppProduct:
        """Get details of a specific in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.

        Returns:
            In-app product details.
        """
        self._logger.info("Getting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            product_data = service.inappproducts().get(packageName=package_name, sku=sku).execute()

            # Get default price if available
            default_price = None
            if "defaultPrice" in product_data:
                default_price = product_data["defaultPrice"]

            # Get localized listings
            listings = product_data.get("listings", {})
            default_listing = listings.get(product_data.get("defaultLanguage", "en-US"), {})

            return InAppProduct(
                sku=product_data.get("sku", ""),
                package_name=package_name,
                product_type=product_data.get("purchaseType", "managedProduct"),
                status=product_data.get("status"),
                default_language=product_data.get("defaultLanguage"),
                title=default_listing.get("title"),
                description=default_listing.get("description"),
                default_price=default_price,
            )

        except HttpError as e:
            self._logger.exception("Failed to get in-app product", error=str(e))
            raise PlayStoreClientError(f"Failed to get in-app product: {e.reason}") from e

    def create_in_app_product(
        self,
        package_name: str,
        sku: str,
        product_type: str,
        default_language: str,
        title: str,
        description: str,
        default_price_amount: str,
        default_price_currency: str,
    ) -> InAppProductUpsertResult:
        """Create a new in-app product (managed product or subscription)."""
        self._logger.info("Creating in-app product", package_name=package_name, sku=sku)
        service = self._get_service()
        price_micros = str(int(float(default_price_amount) * 1_000_000))
        body = {
            "packageName": package_name,
            "sku": sku,
            "purchaseType": product_type,
            "defaultLanguage": default_language,
            "status": "active",
            "listings": {default_language: {"title": title, "description": description}},
            "defaultPrice": {"priceMicros": price_micros, "currency": default_price_currency},
        }
        try:
            service.inappproducts().insert(packageName=package_name, body=body).execute()
            return InAppProductUpsertResult(
                success=True, package_name=package_name, sku=sku,
                message=f"Created in-app product '{sku}' successfully.",
            )
        except HttpError as e:
            self._logger.exception("Failed to create in-app product", error=str(e))
            return InAppProductUpsertResult(
                success=False, package_name=package_name, sku=sku,
                message=f"Failed to create in-app product: {e.reason}", error=str(e),
            )

    def update_in_app_product(
        self,
        package_name: str,
        sku: str,
        title: str | None = None,
        description: str | None = None,
        default_price_amount: str | None = None,
        default_price_currency: str | None = None,
        status: str | None = None,
    ) -> InAppProductUpsertResult:
        """Update an existing in-app product."""
        self._logger.info("Updating in-app product", package_name=package_name, sku=sku)
        service = self._get_service()
        try:
            existing = service.inappproducts().get(packageName=package_name, sku=sku).execute()
            if title or description:
                lang = existing.get("defaultLanguage", "en-US")
                listings = existing.get("listings", {})
                listing = listings.get(lang, {})
                if title:
                    listing["title"] = title
                if description:
                    listing["description"] = description
                listings[lang] = listing
                existing["listings"] = listings
            if default_price_amount:
                currency = default_price_currency or existing.get("defaultPrice", {}).get("currency", "USD")
                existing["defaultPrice"] = {
                    "priceMicros": str(int(float(default_price_amount) * 1_000_000)),
                    "currency": currency,
                }
            if status:
                existing["status"] = status
            service.inappproducts().update(packageName=package_name, sku=sku, body=existing).execute()
            return InAppProductUpsertResult(
                success=True, package_name=package_name, sku=sku,
                message=f"Updated in-app product '{sku}' successfully.",
            )
        except HttpError as e:
            self._logger.exception("Failed to update in-app product", error=str(e))
            return InAppProductUpsertResult(
                success=False, package_name=package_name, sku=sku,
                message=f"Failed to update in-app product: {e.reason}", error=str(e),
            )

    def delete_in_app_product(self, package_name: str, sku: str) -> dict:
        """Delete an in-app product."""
        self._logger.info("Deleting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()
        try:
            service.inappproducts().delete(packageName=package_name, sku=sku).execute()
            return {"success": True, "package_name": package_name, "sku": sku,
                    "message": f"Deleted in-app product '{sku}' successfully."}
        except HttpError as e:
            self._logger.exception("Failed to delete in-app product", error=str(e))
            return {"success": False, "package_name": package_name, "sku": sku,
                    "message": f"Failed to delete in-app product: {e.reason}", "error": str(e)}

    # =========================================================================
    # Store Listings API
    # =========================================================================

    def get_listing(self, package_name: str, language: str = "en-US") -> Listing:
        """Get store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).

        Returns:
            Store listing information.
        """
        self._logger.info("Getting store listing", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            listing_data = (
                service.edits()
                .listings()
                .get(packageName=package_name, editId=edit_id, language=language)
                .execute()
            )

            return Listing(
                language=language,
                title=listing_data.get("title"),
                full_description=listing_data.get("fullDescription"),
                short_description=listing_data.get("shortDescription"),
                video=listing_data.get("video"),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    def update_listing(
        self,
        package_name: str,
        language: str,
        title: str | None = None,
        full_description: str | None = None,
        short_description: str | None = None,
        video: str | None = None,
    ) -> ListingUpdateResult:
        """Update store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).
            title: App title (max 30 characters).
            full_description: Full description (max 4000 characters).
            short_description: Short description (max 80 characters).
            video: YouTube video URL.

        Returns:
            Update result.
        """
        self._logger.info("Updating store listing", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get current listing
            try:
                current_listing = (
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                    .execute()
                )
            except HttpError:
                current_listing = {}

            # Build update body with only provided fields
            update_body: dict[str, Any] = {}
            if title is not None:
                update_body["title"] = title
            else:
                update_body["title"] = current_listing.get("title", "")

            if full_description is not None:
                update_body["fullDescription"] = full_description
            else:
                update_body["fullDescription"] = current_listing.get("fullDescription", "")

            if short_description is not None:
                update_body["shortDescription"] = short_description
            else:
                update_body["shortDescription"] = current_listing.get("shortDescription", "")

            if video is not None:
                update_body["video"] = video

            # Update listing
            service.edits().listings().update(
                packageName=package_name,
                editId=edit_id,
                language=language,
                body=update_body,
            ).execute()

            self._commit_edit(package_name, edit_id)

            return ListingUpdateResult(
                success=True,
                package_name=package_name,
                language=language,
                message=f"Successfully updated listing for {language}",
            )

        except HttpError as e:
            self._logger.exception("Failed to update listing", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ListingUpdateResult(
                success=False,
                package_name=package_name,
                language=language,
                message=f"Failed to update listing: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Failed to update listing", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ListingUpdateResult(
                success=False,
                package_name=package_name,
                language=language,
                message=f"Failed to update listing: {e}",
                error=str(e),
            )

    def delete_listing(self, package_name: str, language: str) -> ListingDeleteResult:
        """Delete the store listing for a specific language."""
        self._logger.info("Deleting listing", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)
        try:
            service.edits().listings().delete(
                packageName=package_name, editId=edit_id, language=language
            ).execute()
            self._commit_edit(package_name, edit_id)
            return ListingDeleteResult(
                success=True, package_name=package_name, language=language,
                message=f"Deleted store listing for language '{language}'.",
            )
        except HttpError as e:
            self._logger.exception("Failed to delete listing", error=str(e))
            return ListingDeleteResult(
                success=False, package_name=package_name, language=language,
                message=f"Failed to delete listing: {e.reason}", error=str(e),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    def delete_all_listings(self, package_name: str) -> ListingDeleteResult:
        """Delete all store listings for an app."""
        self._logger.info("Deleting all listings", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)
        try:
            service.edits().listings().deleteall(
                packageName=package_name, editId=edit_id
            ).execute()
            self._commit_edit(package_name, edit_id)
            return ListingDeleteResult(
                success=True, package_name=package_name,
                message="Deleted all store listings.",
            )
        except HttpError as e:
            self._logger.exception("Failed to delete all listings", error=str(e))
            return ListingDeleteResult(
                success=False, package_name=package_name,
                message=f"Failed to delete all listings: {e.reason}", error=str(e),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    def convert_region_prices(
        self, package_name: str, price_amount: str, currency_code: str
    ) -> ConvertRegionPricesResult:
        """Convert a base price to all regional equivalents."""
        self._logger.info("Converting region prices", package_name=package_name)
        service = self._get_service()
        price_micros = str(int(float(price_amount) * 1_000_000))
        try:
            result = service.monetization().convertRegionPrices(
                packageName=package_name,
                body={"price": {"priceMicros": price_micros, "currencyCode": currency_code}},
            ).execute()
            converted: list[RegionPrice] = []
            for region_code, price_data in result.get("convertedRegionPrices", {}).items():
                p = price_data.get("price", {})
                converted.append(RegionPrice(
                    region_code=region_code,
                    price_micros=p.get("priceMicros", "0"),
                    currency_code=p.get("currencyCode", ""),
                ))
            return ConvertRegionPricesResult(success=True, converted_prices=converted)
        except HttpError as e:
            self._logger.exception("Failed to convert region prices", error=str(e))
            return ConvertRegionPricesResult(
                success=False, converted_prices=[], error=str(e),
            )

    def batch_update_listings(
        self,
        package_name: str,
        updates: list[dict[str, Any]],
        commit: bool = False,
    ) -> ListingBatchUpdateResult:
        """Validate or update store listings for multiple languages.

        Dry-run is the default and performs local validation only. A Google Play
        edit is created only when commit is explicitly true and all inputs pass
        validation.

        Args:
            package_name: App package name.
            updates: Listing updates. Each item must include language and may
                include title, short_description, full_description, and video.
            commit: If true, apply and commit all updates in one edit.

        Returns:
            Batch validation/update result.
        """
        errors: list[dict[str, Any]] = []
        validated_languages: list[str] = []
        normalized_updates: list[dict[str, Any]] = []

        for index, update in enumerate(updates):
            language = update.get("language")
            if not isinstance(language, str) or not language:
                errors.append(
                    {
                        "index": index,
                        "language": language,
                        "field": "language",
                        "message": "language is required",
                    }
                )
                continue

            provided_fields = {
                field: update[field]
                for field in ("title", "short_description", "full_description", "video")
                if field in update
            }
            if not provided_fields:
                errors.append(
                    {
                        "index": index,
                        "language": language,
                        "field": "updates",
                        "message": "At least one listing field must be provided",
                    }
                )
                continue

            validation_errors = self.validate_listing_text(
                title=update.get("title"),
                short_description=update.get("short_description"),
                full_description=update.get("full_description"),
            )
            if validation_errors:
                for validation_error in validation_errors:
                    error_data = validation_error.model_dump()
                    error_data["index"] = index
                    error_data["language"] = language
                    errors.append(error_data)
                continue

            validated_languages.append(language)
            normalized_updates.append({"language": language, **provided_fields})

        if errors:
            return ListingBatchUpdateResult(
                success=False,
                package_name=package_name,
                commit=False,
                validated_languages=validated_languages,
                errors=errors,
                message="Listing batch validation failed; no edit was created.",
            )

        if not commit:
            return ListingBatchUpdateResult(
                success=True,
                package_name=package_name,
                commit=False,
                validated_languages=validated_languages,
                message="Listing batch dry-run passed; no edit was created.",
            )

        service = self._get_service()
        edit_id = self._create_edit(package_name)
        updated_languages: list[str] = []

        try:
            for update in normalized_updates:
                language = update["language"]
                try:
                    current_listing = (
                        service.edits()
                        .listings()
                        .get(packageName=package_name, editId=edit_id, language=language)
                        .execute()
                    )
                except HttpError:
                    current_listing = {}

                update_body = {
                    "title": update.get("title", current_listing.get("title", "")),
                    "fullDescription": update.get(
                        "full_description", current_listing.get("fullDescription", "")
                    ),
                    "shortDescription": update.get(
                        "short_description", current_listing.get("shortDescription", "")
                    ),
                }
                if "video" in update:
                    update_body["video"] = update["video"]
                elif current_listing.get("video") is not None:
                    update_body["video"] = current_listing["video"]

                service.edits().listings().update(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    body=update_body,
                ).execute()
                updated_languages.append(language)

            self._commit_edit(package_name, edit_id)
            return ListingBatchUpdateResult(
                success=True,
                package_name=package_name,
                commit=True,
                edit_id=edit_id,
                validated_languages=validated_languages,
                updated_languages=updated_languages,
                message=f"Successfully updated {len(updated_languages)} listing(s).",
            )
        except HttpError as e:
            self._logger.exception("Failed to batch update listings", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ListingBatchUpdateResult(
                success=False,
                package_name=package_name,
                commit=False,
                edit_id=edit_id,
                validated_languages=validated_languages,
                updated_languages=updated_languages,
                errors=[{"message": f"Failed to batch update listings: {e.reason}"}],
                message="Failed to batch update listings; edit was deleted.",
            )
        except Exception as e:
            self._logger.exception("Failed to batch update listings", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ListingBatchUpdateResult(
                success=False,
                package_name=package_name,
                commit=False,
                edit_id=edit_id,
                validated_languages=validated_languages,
                updated_languages=updated_languages,
                errors=[{"message": f"Failed to batch update listings: {e}"}],
                message="Failed to batch update listings; edit was deleted.",
            )

    def list_all_listings(self, package_name: str) -> list[Listing]:
        """List all store listings for all languages.

        Args:
            package_name: App package name.

        Returns:
            List of store listings.
        """
        self._logger.info("Listing all store listings", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits().listings().list(packageName=package_name, editId=edit_id).execute()
            )

            listings: list[Listing] = []
            raw_listings = result.get("listings", [])
            if isinstance(raw_listings, dict):
                for language, listing_data in raw_listings.items():
                    listings.append(
                        Listing(
                            language=language,
                            title=listing_data.get("title"),
                            full_description=listing_data.get("fullDescription"),
                            short_description=listing_data.get("shortDescription"),
                            video=listing_data.get("video"),
                        )
                    )
            else:
                for listing_data in raw_listings:
                    listings.append(
                        Listing(
                            language=listing_data.get("language", ""),
                            title=listing_data.get("title"),
                            full_description=listing_data.get("fullDescription"),
                            short_description=listing_data.get("shortDescription"),
                            video=listing_data.get("video"),
                        )
                    )

            return listings
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Testers API
    # =========================================================================

    def get_testers(self, package_name: str, track: str) -> TesterInfo:
        """Get testers for a specific track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).

        Returns:
            Tester information.
        """
        self._logger.info("Getting testers", package_name=package_name, track=track)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            testers_data = (
                service.edits()
                .testers()
                .get(packageName=package_name, editId=edit_id, track=track)
                .execute()
            )

            individual_emails: list[str] = testers_data.get("testers", [])
            group_emails: list[str] = testers_data.get("googleGroups", [])
            return TesterInfo(
                track=track,
                tester_emails=individual_emails + group_emails,
            )
        except HttpError as e:
            if e.resp.status == 404:
                # No testers configured
                return TesterInfo(track=track, tester_emails=[])
            raise PlayStoreClientError(f"Failed to get testers: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_testers(
        self,
        package_name: str,
        track: str,
        tester_emails: list[str],
        google_group_emails: list[str] | None = None,
    ) -> ListingUpdateResult:
        """Update the list of testers for a track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).
            tester_emails: List of individual tester email addresses.
            google_group_emails: List of Google Group email addresses.

        Returns:
            Update result.
        """
        if google_group_emails is None:
            google_group_emails = []

        self._logger.info(
            "Updating testers",
            package_name=package_name,
            track=track,
            individual_count=len(tester_emails),
            group_count=len(google_group_emails),
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            service.edits().testers().update(
                packageName=package_name,
                editId=edit_id,
                track=track,
                body={"testers": tester_emails, "googleGroups": google_group_emails},
            ).execute()

            self._commit_edit(package_name, edit_id)

            total = len(tester_emails) + len(google_group_emails)

            return ListingUpdateResult(
                success=True,
                package_name=package_name,
                language=track,
                message=f"Successfully updated {total} testers for {track}",
            )

        except HttpError as e:
            self._logger.exception("Failed to update testers", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ListingUpdateResult(
                success=False,
                package_name=package_name,
                language=track,
                message=f"Failed to update testers: {e.reason}",
                error=str(e),
            )

    # =========================================================================
    # Orders API
    # =========================================================================

    def get_order(self, package_name: str, order_id: str) -> Order:
        """Get order details.

        Args:
            package_name: App package name.
            order_id: Order ID.

        Returns:
            Order information.
        """
        self._logger.info("Getting order", package_name=package_name, order_id=order_id)
        service = self._get_service()

        try:
            order_data = service.orders().get(packageName=package_name, orderId=order_id).execute()

            return Order(
                order_id=order_id,
                package_name=package_name,
                product_id=order_data.get("productId"),
                purchase_state=order_data.get("purchaseState"),
                purchase_token=order_data.get("purchaseToken"),
            )

        except HttpError as e:
            self._logger.exception("Failed to get order", error=str(e))
            raise PlayStoreClientError(f"Failed to get order: {e.reason}") from e

    # =========================================================================
    # Expansion Files API
    # =========================================================================

    def get_expansion_file(
        self,
        package_name: str,
        version_code: int,
        expansion_file_type: str = "main",
    ) -> ExpansionFile:
        """Get expansion file information.

        Args:
            package_name: App package name.
            version_code: APK version code.
            expansion_file_type: Type of expansion file (main or patch).

        Returns:
            Expansion file information.
        """
        self._logger.info(
            "Getting expansion file",
            package_name=package_name,
            version_code=version_code,
            type=expansion_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            expansion_data = (
                service.edits()
                .expansionfiles()
                .get(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    expansionFileType=expansion_file_type,
                )
                .execute()
            )

            return ExpansionFile(
                version_code=version_code,
                expansion_file_type=expansion_file_type,
                file_size=expansion_data.get("fileSize"),
                references_version=expansion_data.get("referencesVersion"),
            )

        except HttpError as e:
            if e.resp.status == 404:
                # No expansion file
                return ExpansionFile(
                    version_code=version_code,
                    expansion_file_type=expansion_file_type,
                )
            self._logger.exception("Failed to get expansion file", error=str(e))
            raise PlayStoreClientError(f"Failed to get expansion file: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def upload_deobfuscation_file(
        self,
        package_name: str,
        version_code: int,
        file_path: str,
        deobfuscation_file_type: str = "proguard",
    ) -> DeobfuscationFileResult:
        """Upload a deobfuscation (ProGuard/R8) mapping file for an APK version.

        Args:
            package_name: App package name.
            version_code: APK version code to associate the mapping with.
            file_path: Absolute path to the mapping.txt file.
            deobfuscation_file_type: Type of mapping file - 'proguard' or 'nativeCode'.

        Returns:
            Upload result.
        """
        self._logger.info(
            "Uploading deobfuscation file",
            package_name=package_name,
            version_code=version_code,
            file_path=file_path,
            type=deobfuscation_file_type,
        )

        if not os.path.isfile(file_path):
            return DeobfuscationFileResult(
                success=False,
                package_name=package_name,
                version_code=version_code,
                deobfuscation_file_type=deobfuscation_file_type,
                message=f"File not found: {file_path}",
            )

        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(
                file_path,
                mimetype="application/octet-stream",
                resumable=False,
            )
            service.edits().deobfuscationfiles().upload(
                packageName=package_name,
                editId=edit_id,
                apkVersionCode=version_code,
                deobfuscationFileType=deobfuscation_file_type,
                media_body=media,
            ).execute()

            self._commit_edit(package_name, edit_id)

            return DeobfuscationFileResult(
                success=True,
                package_name=package_name,
                version_code=version_code,
                deobfuscation_file_type=deobfuscation_file_type,
                message=(
                    f"Successfully uploaded {deobfuscation_file_type} mapping "
                    f"for version {version_code}"
                ),
            )

        except HttpError as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeobfuscationFileResult(
                success=False,
                package_name=package_name,
                version_code=version_code,
                deobfuscation_file_type=deobfuscation_file_type,
                message=f"Failed to upload deobfuscation file: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._delete_edit(package_name, edit_id)
            return DeobfuscationFileResult(
                success=False,
                package_name=package_name,
                version_code=version_code,
                deobfuscation_file_type=deobfuscation_file_type,
                message=f"Failed to upload deobfuscation file: {e}",
                error=str(e),
            )

    def list_bundles(self, package_name: str) -> list[BundleInfo]:
        """List all AAB bundles for the app.

        Args:
            package_name: App package name.

        Returns:
            List of bundle information objects.
        """
        self._logger.info("Listing bundles", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits()
                .bundles()
                .list(packageName=package_name, editId=edit_id)
                .execute()
            )

            bundles = []
            for b in result.get("bundles", []):
                bundles.append(
                    BundleInfo(
                        package_name=package_name,
                        version_code=int(b.get("versionCode", 0)),
                        sha1=b.get("sha1"),
                        sha256=b.get("sha256"),
                    )
                )
            return bundles

        except HttpError as e:
            self._logger.exception("Failed to list bundles", error=str(e))
            raise PlayStoreClientError(f"Failed to list bundles: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def list_generated_apks(
        self,
        package_name: str,
        bundle_version_code: int,
    ) -> list[GeneratedApkInfo]:
        """List APKs generated from a specific AAB bundle version.

        Args:
            package_name: App package name.
            bundle_version_code: Version code of the bundle to query.

        Returns:
            List of generated APK info objects.
        """
        self._logger.info(
            "Listing generated APKs",
            package_name=package_name,
            bundle_version_code=bundle_version_code,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits()
                .generatedapks()
                .list(
                    packageName=package_name,
                    editId=edit_id,
                    versionCode=bundle_version_code,
                )
                .execute()
            )

            apks = []
            for apk in result.get("generatedApks", []):
                split_types = []
                if apk.get("generatedSplitApks"):
                    split_types.append("splits")
                if apk.get("generatedUniversalApk"):
                    split_types.append("universal")
                if apk.get("generatedStandaloneApks"):
                    split_types.append("standalone")

                apks.append(
                    GeneratedApkInfo(
                        package_name=package_name,
                        bundle_version_code=bundle_version_code,
                        download_id=apk.get("downloadId"),
                        variant_id=apk.get("variantId"),
                        target_sdk_version=apk.get("targetSdkVersion"),
                        min_sdk_version=apk.get("minSdkVersion"),
                        split_types=split_types,
                    )
                )
            return apks

        except HttpError as e:
            self._logger.exception("Failed to list generated APKs", error=str(e))
            raise PlayStoreClientError(f"Failed to list generated APKs: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Images API
    # =========================================================================

    def list_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> list[ImageInfo]:
        """List store listing images of a given type and language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US).
            image_type: One of: phoneScreenshots, sevenInchScreenshots,
                        tenInchScreenshots, tvScreenshots, wearScreenshots,
                        icon, featureGraphic, tvBanner, promoGraphic.

        Returns:
            List of image info objects.
        """
        self._logger.info(
            "Listing images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits()
                .images()
                .list(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                )
                .execute()
            )

            return [
                ImageInfo(
                    image_id=img["id"],
                    url=img.get("url", ""),
                    sha1=img.get("sha1"),
                    sha256=img.get("sha256"),
                )
                for img in result.get("images", [])
            ]
        finally:
            self._delete_edit(package_name, edit_id)

    def upload_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        file_path: str,
    ) -> ImageUploadResult:
        """Upload a store listing image.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US).
            image_type: Image type (e.g., phoneScreenshots, icon, featureGraphic).
            file_path: Absolute path to the image file (PNG or JPEG).

        Returns:
            Upload result with image ID.
        """
        self._logger.info(
            "Uploading image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            file_path=file_path,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            media = MediaFileUpload(file_path, resumable=True)
            result = (
                service.edits()
                .images()
                .upload(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                    media_body=media,
                )
                .execute()
            )

            self._commit_edit(package_name, edit_id)
            img = result.get("image", {})
            return ImageUploadResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                image_id=img.get("id"),
                message=f"Successfully uploaded {image_type} image for {language}",
            )

        except HttpError as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ImageUploadResult(
                success=False,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Failed to upload image: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ImageUploadResult(
                success=False,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Failed to upload image: {e}",
                error=str(e),
            )

    def delete_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        image_id: str,
    ) -> ImageUploadResult:
        """Delete a specific store listing image.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US).
            image_type: Image type.
            image_id: ID of the image to delete.

        Returns:
            Delete result.
        """
        self._logger.info(
            "Deleting image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_id=image_id,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            service.edits().images().delete(
                packageName=package_name,
                editId=edit_id,
                language=language,
                imageType=image_type,
                imageId=image_id,
            ).execute()

            self._commit_edit(package_name, edit_id)
            return ImageUploadResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                image_id=image_id,
                message=f"Successfully deleted image {image_id}",
            )

        except HttpError as e:
            self._logger.exception("Failed to delete image", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ImageUploadResult(
                success=False,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Failed to delete image: {e.reason}",
                error=str(e),
            )

    def delete_all_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> ImageUploadResult:
        """Delete all store listing images of a given type and language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US).
            image_type: Image type to clear.

        Returns:
            Delete result.
        """
        self._logger.info(
            "Deleting all images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            service.edits().images().deleteall(
                packageName=package_name,
                editId=edit_id,
                language=language,
                imageType=image_type,
            ).execute()

            self._commit_edit(package_name, edit_id)
            return ImageUploadResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Successfully deleted all {image_type} images for {language}",
            )

        except HttpError as e:
            self._logger.exception("Failed to delete all images", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ImageUploadResult(
                success=False,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Failed to delete all images: {e.reason}",
                error=str(e),
            )

    def replace_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
        files: list[str],
        replace: bool = True,
    ) -> ImageSetResult:
        """Upload several images in ONE edit and commit once.

        upload_image commits one edit per file, so a language that starts with
        zero screenshots fails on the first file ("too few screenshots"), and a
        set is never swapped atomically. Here: optional deleteall, upload every
        file in order, check the count, then a single commit. Any failure
        deletes the edit, so the live listing is untouched.
        """
        paths = [Path(f) for f in files]
        if not paths:
            raise ValueError("files must not be empty")
        missing = [str(p) for p in paths if not p.is_file()]
        if missing:
            raise ValueError(f"files not found: {missing}")
        self._logger.info(
            "Replacing image set",
            package_name=package_name,
            language=language,
            image_type=image_type,
            count=len(paths),
            replace=replace,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)
        images = service.edits().images()
        try:
            if replace:
                images.deleteall(
                    packageName=package_name, editId=edit_id, language=language, imageType=image_type
                ).execute()
            ids: list[str] = []
            for p in paths:
                res = images.upload(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                    media_body=MediaFileUpload(str(p), resumable=True),
                ).execute()
                ids.append(res.get("image", {}).get("id", ""))
            listed = images.list(
                packageName=package_name, editId=edit_id, language=language, imageType=image_type
            ).execute().get("images", [])
            if replace and len(listed) != len(paths):
                raise RuntimeError(f"edit holds {len(listed)} images, expected {len(paths)}")
            self._commit_edit(package_name, edit_id)
            return ImageSetResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                image_ids=ids,
                count=len(listed),
                message=f"{'Replaced' if replace else 'Appended'} {len(paths)} {image_type} for {language} in one edit",
            )
        except (HttpError, RuntimeError) as e:
            self._logger.exception("Failed to replace image set", error=str(e))
            self._delete_edit(package_name, edit_id)
            return ImageSetResult(
                success=False,
                package_name=package_name,
                language=language,
                image_type=image_type,
                message=f"Failed to replace images (edit discarded, live listing unchanged): {getattr(e, 'reason', e)}",
                error=str(e),
            )

    # =========================================================================
    # App Details API (edits.details)
    # =========================================================================

    def get_app_details_info(self, package_name: str) -> AppDetailsInfo:
        """Get app details including default language and contact info.

        Args:
            package_name: App package name.

        Returns:
            App details info.
        """
        self._logger.info("Getting app details", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits()
                .details()
                .get(packageName=package_name, editId=edit_id)
                .execute()
            )

            return AppDetailsInfo(
                package_name=package_name,
                default_language=result.get("defaultLanguage"),
                contact_email=result.get("contactEmail"),
                contact_phone=result.get("contactPhone"),
                contact_website=result.get("contactWebsite"),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    def update_app_details_info(
        self,
        package_name: str,
        default_language: str | None = None,
        contact_email: str | None = None,
        contact_phone: str | None = None,
        contact_website: str | None = None,
    ) -> AppDetailsUpdateResult:
        """Update app details such as default language and contact info.

        Args:
            package_name: App package name.
            default_language: Default language code (e.g., en-US).
            contact_email: Developer contact email.
            contact_phone: Developer contact phone.
            contact_website: Developer contact website.

        Returns:
            Update result.
        """
        self._logger.info("Updating app details", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            current = (
                service.edits()
                .details()
                .get(packageName=package_name, editId=edit_id)
                .execute()
            )

            body = {
                "defaultLanguage": default_language or current.get("defaultLanguage"),
                "contactEmail": contact_email if contact_email is not None else current.get("contactEmail"),
                "contactPhone": contact_phone if contact_phone is not None else current.get("contactPhone"),
                "contactWebsite": contact_website if contact_website is not None else current.get("contactWebsite"),
            }

            service.edits().details().update(
                packageName=package_name,
                editId=edit_id,
                body=body,
            ).execute()

            self._commit_edit(package_name, edit_id)
            return AppDetailsUpdateResult(
                success=True,
                package_name=package_name,
                message="Successfully updated app details",
            )

        except HttpError as e:
            self._logger.exception("Failed to update app details", error=str(e))
            self._delete_edit(package_name, edit_id)
            return AppDetailsUpdateResult(
                success=False,
                package_name=package_name,
                message=f"Failed to update app details: {e.reason}",
                error=str(e),
            )
        except Exception as e:
            self._logger.exception("Failed to update app details", error=str(e))
            self._delete_edit(package_name, edit_id)
            return AppDetailsUpdateResult(
                success=False,
                package_name=package_name,
                message=f"Failed to update app details: {e}",
                error=str(e),
            )

    # =========================================================================
    # Country Availability API (edits.countryavailability)
    # =========================================================================

    def get_country_availability(
        self,
        package_name: str,
        track: str,
    ) -> CountryAvailability:
        """Get country availability for a release track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta, production).

        Returns:
            Country availability information.
        """
        self._logger.info(
            "Getting country availability",
            package_name=package_name,
            track=track,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = (
                service.edits()
                .countryavailability()
                .get(packageName=package_name, editId=edit_id, track=track)
                .execute()
            )

            countries = [
                c.get("countryCode", "")
                for c in result.get("countries", [])
            ]
            return CountryAvailability(
                package_name=package_name,
                track=track,
                countries=countries,
                rest_of_world=result.get("restOfWorld", False),
            )
        except HttpError as e:
            if e.resp.status == 404:
                return CountryAvailability(package_name=package_name, track=track)
            raise PlayStoreClientError(f"Failed to get country availability: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_country_availability(
        self,
        package_name: str,
        track: str,
        countries: list[str],
        rest_of_world: bool = False,
    ) -> CountryAvailabilityUpdateResult:
        """Set the list of countries where a track is available."""
        self._logger.info("Updating country availability", package_name=package_name, track=track)
        service = self._get_service()
        edit_id = self._create_edit(package_name)
        try:
            body = {
                "countries": [{"countryCode": c} for c in countries],
                "restOfWorld": rest_of_world,
            }
            service.edits().countryavailability().update(
                packageName=package_name, editId=edit_id, track=track, body=body
            ).execute()
            self._commit_edit(package_name, edit_id)
            return CountryAvailabilityUpdateResult(
                success=True, package_name=package_name, track=track,
                countries_set=countries, rest_of_world=rest_of_world,
                message=f"Updated country availability for track '{track}': {len(countries)} countries.",
            )
        except HttpError as e:
            self._logger.exception("Failed to update country availability", error=str(e))
            return CountryAvailabilityUpdateResult(
                success=False, package_name=package_name, track=track,
                countries_set=[], rest_of_world=rest_of_world,
                message=f"Failed to update country availability: {e.reason}", error=str(e),
            )
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Users API
    # =========================================================================

    def list_users(self, developer_id: str) -> list[UserInfo]:
        """List all users in a developer account.

        Args:
            developer_id: Developer account ID (numeric, from Play Console URL).

        Returns:
            List of user info objects.
        """
        self._logger.info("Listing users", developer_id=developer_id)
        service = self._get_service()

        try:
            result = service.users().list(
                parent=f"developers/{developer_id}"
            ).execute()

            users = []
            for u in result.get("users", []):
                grants = [
                    GrantInfo(
                        package_name=g.get("packageName", ""),
                        app_level_permissions=g.get("appLevelPermissions", []),
                    )
                    for g in u.get("grants", [])
                ]
                users.append(
                    UserInfo(
                        name=u.get("name"),
                        email=u.get("email", ""),
                        access_state=u.get("accessState"),
                        grants=grants,
                    )
                )
            return users

        except HttpError as e:
            raise PlayStoreClientError(f"Failed to list users: {e.reason}") from e

    def create_user(
        self,
        developer_id: str,
        email: str,
        access_state: str = "accessGranted",
    ) -> UserOperationResult:
        """Add a user to the developer account.

        Args:
            developer_id: Developer account ID.
            email: User email address.
            access_state: Account-level access state. One of:
                          accessGranted, accessExpired, accessRevoked.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Creating user",
            developer_id=developer_id,
            email=email,
            access_state=access_state,
        )
        service = self._get_service()

        try:
            service.users().create(
                parent=f"developers/{developer_id}",
                body={"email": email, "accessState": access_state},
            ).execute()

            return UserOperationResult(
                success=True,
                email=email,
                message=f"Successfully added user {email}",
            )

        except HttpError as e:
            self._logger.exception("Failed to create user", error=str(e))
            return UserOperationResult(
                success=False,
                email=email,
                message=f"Failed to add user: {e.reason}",
                error=str(e),
            )

    def delete_user(
        self,
        developer_id: str,
        email: str,
    ) -> UserOperationResult:
        """Remove a user from the developer account.

        Args:
            developer_id: Developer account ID.
            email: User email address to remove.

        Returns:
            Operation result.
        """
        self._logger.info("Deleting user", developer_id=developer_id, email=email)
        service = self._get_service()

        try:
            service.users().delete(
                name=f"developers/{developer_id}/users/{email}"
            ).execute()

            return UserOperationResult(
                success=True,
                email=email,
                message=f"Successfully removed user {email}",
            )

        except HttpError as e:
            self._logger.exception("Failed to delete user", error=str(e))
            return UserOperationResult(
                success=False,
                email=email,
                message=f"Failed to remove user: {e.reason}",
                error=str(e),
            )

    def update_user(
        self,
        developer_id: str,
        email: str,
        access_state: str,
    ) -> UserOperationResult:
        """Update a user's account-level access state."""
        self._logger.info("Updating user", developer_id=developer_id, email=email)
        service = self._get_service()
        try:
            service.users().patch(
                name=f"developers/{developer_id}/users/{email}",
                body={"accessState": access_state},
                updateMask="accessState",
            ).execute()
            return UserOperationResult(
                success=True, email=email,
                message=f"Updated user {email} access state to '{access_state}'.",
            )
        except HttpError as e:
            self._logger.exception("Failed to update user", error=str(e))
            return UserOperationResult(
                success=False, email=email,
                message=f"Failed to update user: {e.reason}", error=str(e),
            )

    # =========================================================================
    # Grants API
    # =========================================================================

    def create_grant(
        self,
        developer_id: str,
        email: str,
        package_name: str,
        app_level_permissions: list[str],
    ) -> UserOperationResult:
        """Grant a user app-level permissions.

        Args:
            developer_id: Developer account ID.
            email: User email address.
            package_name: App package name to grant access to.
            app_level_permissions: List of permissions to grant. Valid values include:
                canAccessStats, canManageProductionRelease, canManageTestTracks,
                canManageStorePresence, canReplyToReviews.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Creating grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()

        try:
            service.grants().create(
                parent=f"developers/{developer_id}/users/{email}",
                body={
                    "packageName": package_name,
                    "appLevelPermissions": app_level_permissions,
                },
            ).execute()

            return UserOperationResult(
                success=True,
                email=email,
                message=f"Successfully granted permissions on {package_name} to {email}",
            )

        except HttpError as e:
            self._logger.exception("Failed to create grant", error=str(e))
            return UserOperationResult(
                success=False,
                email=email,
                message=f"Failed to create grant: {e.reason}",
                error=str(e),
            )

    def delete_grant(
        self,
        developer_id: str,
        email: str,
        package_name: str,
    ) -> UserOperationResult:
        """Revoke a user's app-level permissions.

        Args:
            developer_id: Developer account ID.
            email: User email address.
            package_name: App package name to revoke access from.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Deleting grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()

        try:
            service.grants().delete(
                name=f"developers/{developer_id}/users/{email}/grants/{package_name}"
            ).execute()

            return UserOperationResult(
                success=True,
                email=email,
                message=f"Successfully revoked permissions on {package_name} from {email}",
            )

        except HttpError as e:
            self._logger.exception("Failed to delete grant", error=str(e))
            return UserOperationResult(
                success=False,
                email=email,
                message=f"Failed to revoke grant: {e.reason}",
                error=str(e),
            )

    def update_grant(
        self,
        developer_id: str,
        email: str,
        package_name: str,
        app_level_permissions: list[str],
    ) -> UserOperationResult:
        """Update a user's app-level permissions on a specific app."""
        self._logger.info("Updating grant", developer_id=developer_id,
                          email=email, package_name=package_name)
        service = self._get_service()
        try:
            service.grants().patch(
                name=f"developers/{developer_id}/users/{email}/grants/{package_name}",
                body={"appLevelPermissions": app_level_permissions},
                updateMask="appLevelPermissions",
            ).execute()
            return UserOperationResult(
                success=True, email=email,
                message=f"Updated permissions for {email} on {package_name}: {app_level_permissions}",
            )
        except HttpError as e:
            self._logger.exception("Failed to update grant", error=str(e))
            return UserOperationResult(
                success=False, email=email,
                message=f"Failed to update grant: {e.reason}", error=str(e),
            )

    # =========================================================================
    # Orders Refund API
    # =========================================================================

    def refund_order(
        self,
        package_name: str,
        order_id: str,
        revoke: bool = False,
    ) -> RefundResult:
        """Refund an order.

        Args:
            package_name: App package name.
            order_id: Order ID to refund.
            revoke: If True, also revokes the user's entitlement to the purchase.

        Returns:
            Refund result.
        """
        self._logger.info(
            "Refunding order",
            package_name=package_name,
            order_id=order_id,
            revoke=revoke,
        )
        service = self._get_service()

        try:
            service.orders().refund(
                packageName=package_name,
                orderId=order_id,
                revoke=revoke,
            ).execute()

            return RefundResult(
                success=True,
                order_id=order_id,
                package_name=package_name,
                revoked=revoke,
                message=f"Successfully refunded order {order_id}"
                + (" and revoked entitlement" if revoke else ""),
            )

        except HttpError as e:
            self._logger.exception("Failed to refund order", error=str(e))
            return RefundResult(
                success=False,
                order_id=order_id,
                package_name=package_name,
                message=f"Failed to refund order: {e.reason}",
                error=str(e),
            )

    # =========================================================================
    # Purchases - Products (one-time in-app purchases)
    # =========================================================================

    def get_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchase:
        """Get the status of a one-time in-app product purchase.

        Args:
            package_name: App package name.
            product_id: Product SKU.
            token: Purchase token from the client.

        Returns:
            Product purchase status.
        """
        self._logger.info(
            "Getting product purchase",
            package_name=package_name,
            product_id=product_id,
        )
        service = self._get_service()

        try:
            result = (
                service.purchases()
                .products()
                .get(
                    packageName=package_name,
                    productId=product_id,
                    token=token,
                )
                .execute()
            )

            purchase_time_ms = result.get("purchaseTimeMillis")
            from datetime import datetime, timezone
            purchase_time = (
                datetime.fromtimestamp(int(purchase_time_ms) / 1000, tz=timezone.utc)
                if purchase_time_ms
                else None
            )

            return ProductPurchase(
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                purchase_time=purchase_time,
                purchase_state=result.get("purchaseState"),
                consumption_state=result.get("consumptionState"),
                developer_payload=result.get("developerPayload"),
                order_id=result.get("orderId"),
                acknowledged=bool(result.get("acknowledgementState", 0)),
                quantity=result.get("quantity"),
            )

        except HttpError as e:
            raise PlayStoreClientError(f"Failed to get product purchase: {e.reason}") from e

    def acknowledge_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
        developer_payload: str = "",
    ) -> UserOperationResult:
        """Acknowledge a one-time in-app product purchase.

        Must be called within 3 days of purchase, or the purchase will be reversed.

        Args:
            package_name: App package name.
            product_id: Product SKU.
            token: Purchase token from the client.
            developer_payload: Optional developer payload string.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Acknowledging product purchase",
            package_name=package_name,
            product_id=product_id,
        )
        service = self._get_service()

        try:
            service.purchases().products().acknowledge(
                packageName=package_name,
                productId=product_id,
                token=token,
                body={"developerPayload": developer_payload},
            ).execute()

            return UserOperationResult(
                success=True,
                email="",
                message=f"Successfully acknowledged purchase of {product_id}",
            )

        except HttpError as e:
            self._logger.exception("Failed to acknowledge purchase", error=str(e))
            return UserOperationResult(
                success=False,
                email="",
                message=f"Failed to acknowledge purchase: {e.reason}",
                error=str(e),
            )

    def consume_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchaseOperationResult:
        """Consume a one-time in-app product purchase.

        Consuming a purchase makes the product available for repurchase. This
        should only be used for consumable in-app products after entitlement is
        granted.

        Args:
            package_name: App package name.
            product_id: Product SKU.
            token: Purchase token from the client.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Consuming product purchase",
            package_name=package_name,
            product_id=product_id,
        )
        service = self._get_service()

        try:
            service.purchases().products().consume(
                packageName=package_name,
                productId=product_id,
                token=token,
            ).execute()

            return ProductPurchaseOperationResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                message=f"Successfully consumed purchase of {product_id}",
            )

        except HttpError as e:
            self._logger.exception("Failed to consume purchase", error=str(e))
            return ProductPurchaseOperationResult(
                success=False,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                message=f"Failed to consume purchase: {e.reason}",
                error=str(e),
            )

    # =========================================================================
    # Purchases - Subscriptions v2
    # =========================================================================

    def get_subscription_purchase_v2(
        self,
        package_name: str,
        token: str,
    ) -> SubscriptionPurchaseV2:
        """Get subscription purchase details using the v2 API.

        Args:
            package_name: App package name.
            token: Purchase token from the client.

        Returns:
            Subscription purchase v2 status.
        """
        self._logger.info(
            "Getting subscription purchase v2",
            package_name=package_name,
        )
        service = self._get_service()

        try:
            result = (
                service.purchases()
                .subscriptionsv2()
                .get(packageName=package_name, token=token)
                .execute()
            )

            from datetime import datetime, timezone

            def parse_time(ts: str | None) -> datetime | None:
                if not ts:
                    return None
                try:
                    return datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    return None

            line_items = result.get("lineItems", [])
            first_item = line_items[0] if line_items else {}

            return SubscriptionPurchaseV2(
                package_name=package_name,
                purchase_token=token,
                subscription_state=result.get("subscriptionState"),
                latest_order_id=result.get("latestOrderId"),
                start_time=parse_time(result.get("startTime")),
                expiry_time=parse_time(first_item.get("expiryTime")),
                auto_renewing=result.get("cancelSurveyResult") is None
                and result.get("subscriptionState") == "SUBSCRIPTION_STATE_ACTIVE",
                product_id=first_item.get("productId"),
                base_plan_id=first_item.get("offerDetails", {}).get("basePlanId"),
                offer_id=first_item.get("offerDetails", {}).get("offerId"),
            )

        except HttpError as e:
            raise PlayStoreClientError(
                f"Failed to get subscription purchase v2: {e.reason}"
            ) from e

    def cancel_subscription_v2(
        self,
        package_name: str,
        token: str,
    ) -> UserOperationResult:
        """Cancel a subscription using the v2 API.

        Args:
            package_name: App package name.
            token: Purchase token from the client.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Canceling subscription v2",
            package_name=package_name,
        )
        service = self._get_service()

        try:
            service.purchases().subscriptionsv2().cancel(
                packageName=package_name,
                token=token,
                body={},
            ).execute()

            return UserOperationResult(
                success=True,
                email="",
                message="Successfully canceled subscription",
            )

        except HttpError as e:
            self._logger.exception("Failed to cancel subscription", error=str(e))
            return UserOperationResult(
                success=False,
                email="",
                message=f"Failed to cancel subscription: {e.reason}",
                error=str(e),
            )

    def revoke_subscription_v2(
        self,
        package_name: str,
        token: str,
    ) -> UserOperationResult:
        """Revoke a subscription using the v2 API (cancels and immediately expires).

        Args:
            package_name: App package name.
            token: Purchase token from the client.

        Returns:
            Operation result.
        """
        self._logger.info(
            "Revoking subscription v2",
            package_name=package_name,
        )
        service = self._get_service()

        try:
            service.purchases().subscriptionsv2().revoke(
                packageName=package_name,
                token=token,
                body={},
            ).execute()

            return UserOperationResult(
                success=True,
                email="",
                message="Successfully revoked subscription",
            )

        except HttpError as e:
            self._logger.exception("Failed to revoke subscription", error=str(e))
            return UserOperationResult(
                success=False,
                email="",
                message=f"Failed to revoke subscription: {e.reason}",
                error=str(e),
            )

    def defer_subscription(
        self,
        package_name: str,
        subscription_id: str,
        token: str,
        expected_expiry_time_millis: str,
        desired_expiry_time_millis: str,
    ) -> SubscriptionDeferResult:
        """Defer a subscription's renewal to a future time."""
        self._logger.info("Deferring subscription", package_name=package_name,
                          subscription_id=subscription_id)
        service = self._get_service()
        try:
            result = service.purchases().subscriptions().defer(
                packageName=package_name,
                subscriptionId=subscription_id,
                token=token,
                body={
                    "deferralInfo": {
                        "expectedExpiryTimeMillis": expected_expiry_time_millis,
                        "desiredExpiryTimeMillis": desired_expiry_time_millis,
                    }
                },
            ).execute()
            new_expiry = result.get("newExpiryTimeMillis")
            return SubscriptionDeferResult(
                success=True, package_name=package_name, subscription_id=subscription_id,
                new_expiry_time_millis=new_expiry,
                message=f"Deferred subscription. New expiry: {new_expiry} ms.",
            )
        except HttpError as e:
            self._logger.exception("Failed to defer subscription", error=str(e))
            return SubscriptionDeferResult(
                success=False, package_name=package_name, subscription_id=subscription_id,
                message=f"Failed to defer subscription: {e.reason}", error=str(e),
            )

    # =========================================================================
    # Play Developer Reporting API
    # =========================================================================

    def _parse_date(self, time_unit: dict[str, Any]) -> str:
        """Convert Reporting API TimeUnit dict to YYYY-MM-DD string."""
        y = time_unit.get("year", 0)
        m = time_unit.get("month", 0)
        d = time_unit.get("day", 0)
        return f"{y:04d}-{m:02d}-{d:02d}"

    def _build_time_unit(self, date_str: str) -> dict[str, Any]:
        """Convert YYYY-MM-DD string to Reporting API TimeUnit dict."""
        parts = date_str.split("-")
        return {"year": int(parts[0]), "month": int(parts[1]), "day": int(parts[2])}

    # Maps metric set name → vitals sub-resource method name in the client library
    _METRIC_SET_RESOURCE: dict[str, str] = {
        "crashRateMetricSet": "crashrate",
        "anrRateMetricSet": "anrrate",
        "slowStartRateMetricSet": "slowstartrate",
        "slowRenderingRateMetricSet": "slowrenderingrate",
        "excessiveWakeupRateMetricSet": "excessivewakeuprate",
        "stuckBackgroundWakelockRateMetricSet": "stuckbackgroundwakelockrate",
        "lmkRateMetricSet": "lmkrate",
    }

    def _query_metric_set(
        self,
        package_name: str,
        metric_set_name: str,
        metrics: list[str],
        dimensions: list[str],
        start_date: str,
        end_date: str,
        aggregation_period: str = "DAILY",
    ) -> "VitalsQueryResult":
        """Generic helper to query any Reporting API metric set."""
        from play_store_mcp.models import VitalsDataPoint, VitalsQueryResult

        service = self._get_reporting_service()

        body: dict[str, Any] = {
            "timelineSpec": {
                "aggregationPeriod": aggregation_period,
                "startTime": self._build_time_unit(start_date),
                "endTime": self._build_time_unit(end_date),
            },
            "metrics": metrics,
        }
        if dimensions:
            body["dimensions"] = dimensions

        self._logger.info(
            "Querying metric set",
            package_name=package_name,
            metric_set=metric_set_name,
            start=start_date,
            end=end_date,
        )

        resource_method = self._METRIC_SET_RESOURCE.get(metric_set_name)
        if not resource_method:
            raise PlayStoreClientError(f"Unknown metric set: {metric_set_name}")

        try:
            resource = getattr(service.vitals(), resource_method)()
            result = resource.query(
                name=f"apps/{package_name}/{metric_set_name}", body=body
            ).execute()

            data_points: list[VitalsDataPoint] = []
            for row in result.get("rows", []):
                dims: dict[str, str] = {}
                for d in row.get("dimensions", []):
                    key = d.get("dimension", "")
                    val = d.get("stringValue") or d.get("int64Value") or d.get("decimalValue", {}).get("value", "")
                    dims[key] = str(val)

                met: dict[str, float | None] = {}
                for m in row.get("metrics", []):
                    key = m.get("metric", "")
                    decimal = m.get("decimalValue", {})
                    val_str = decimal.get("value") if decimal else None
                    met[key] = float(val_str) if val_str is not None else None

                date_str = self._parse_date(row.get("startTime", {}))
                data_points.append(
                    VitalsDataPoint(
                        date=date_str,
                        aggregation_period=aggregation_period,
                        dimensions=dims,
                        metrics=met,
                    )
                )

            display_name = metric_set_name.replace("MetricSet", "")
            return VitalsQueryResult(
                package_name=package_name,
                metric_set=display_name,
                aggregation_period=aggregation_period,
                data_points=data_points,
                row_count=len(data_points),
            )

        except HttpError as e:
            self._logger.exception("Reporting API query failed", error=str(e))
            raise PlayStoreClientError(
                f"Reporting API query failed for {metric_set_name}: {e.reason}"
            ) from e

    def get_crash_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query crash rate metrics from Play Developer Reporting API.

        Requires the service account to have Performance Analysis permission
        in Play Console (Account-level > Performance Analysis).

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions e.g. ['versionCode', 'apiLevel'].

        Returns:
            VitalsQueryResult with crashRate and distinctUsers per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="crashRateMetricSet",
            metrics=["crashRate", "crashRate7dUserWeighted", "crashRate28dUserWeighted", "userPerceivedCrashRate", "userPerceivedCrashRate7dUserWeighted", "userPerceivedCrashRate28dUserWeighted", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def get_anr_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query ANR (Application Not Responding) rate metrics.

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions e.g. ['versionCode', 'apiLevel'].

        Returns:
            VitalsQueryResult with anrRate and distinctUsers per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="anrRateMetricSet",
            metrics=["anrRate", "anrRate7dUserWeighted", "anrRate28dUserWeighted", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def get_slow_startup_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query slow startup rate metrics.

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions.

        Returns:
            VitalsQueryResult with slowStartupRate per day.
        """
        # startType is a required dimension for slowStartRateMetricSet
        dims = list(dimensions) if dimensions else []
        if "startType" not in dims:
            dims = ["startType"] + dims
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="slowStartRateMetricSet",
            metrics=["slowStartRate", "slowStartRate7dUserWeighted", "slowStartRate28dUserWeighted", "distinctUsers"],
            dimensions=dims,
            start_date=start_date,
            end_date=end_date,
        )

    def get_slow_rendering_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query slow rendering rate metrics (< 20fps / < 30fps).

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions.

        Returns:
            VitalsQueryResult with slowRenderingRate20Fps, slowRenderingRate30Fps per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="slowRenderingRateMetricSet",
            metrics=["slowRenderingRate20Fps", "slowRenderingRate30Fps", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def get_excessive_wakeup_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query excessive wakeup rate metrics.

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions.

        Returns:
            VitalsQueryResult with excessiveWakeupRate per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="excessiveWakeupRateMetricSet",
            metrics=["excessiveWakeupRate", "excessiveWakeupRate7dUserWeighted", "excessiveWakeupRate28dUserWeighted", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def get_stuck_wakelock_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query stuck background wakelock rate metrics.

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions.

        Returns:
            VitalsQueryResult with stuckBgWakelockRate per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="stuckBackgroundWakelockRateMetricSet",
            metrics=["stuckBgWakelockRate", "stuckBgWakelockRate7dUserWeighted", "stuckBgWakelockRate28dUserWeighted", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def get_lmk_rate(
        self,
        package_name: str,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
    ) -> "VitalsQueryResult":
        """Query Low Memory Killer (LMK) rate metrics.

        LMK rate measures how often the system kills the app due to memory pressure.
        High LMK rate indicates the app uses too much memory.

        Args:
            package_name: App package name.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD (exclusive).
            dimensions: Optional grouping dimensions.

        Returns:
            VitalsQueryResult with lmkRate per day.
        """
        return self._query_metric_set(
            package_name=package_name,
            metric_set_name="lmkRateMetricSet",
            metrics=["userPerceivedLmkRate", "userPerceivedLmkRate7dUserWeighted", "userPerceivedLmkRate28dUserWeighted", "distinctUsers"],
            dimensions=dimensions or [],
            start_date=start_date,
            end_date=end_date,
        )

    def list_vitals_anomalies(
        self,
        package_name: str,
        filter_str: str | None = None,
    ) -> "list[VitalsAnomaly]":
        """List detected vitals anomalies for an app.

        Anomalies are automatically detected degradations in any vitals metric.

        Args:
            package_name: App package name.
            filter_str: Optional filter string, e.g. 'metric = crashRate'.

        Returns:
            List of VitalsAnomaly objects.
        """
        from play_store_mcp.models import VitalsAnomaly

        service = self._get_reporting_service()
        parent = f"apps/{package_name}"

        self._logger.info("Listing vitals anomalies", package_name=package_name)

        try:
            kwargs: dict[str, Any] = {"parent": parent}
            if filter_str:
                kwargs["filter"] = filter_str

            result = service.anomalies().list(**kwargs).execute()

            anomalies = []
            for a in result.get("anomalies", []):
                dims: dict[str, str] = {}
                for d in a.get("dimensions", []):
                    key = d.get("dimension", "")
                    val = d.get("stringValue") or d.get("int64Value", "")
                    dims[key] = str(val)

                first_time = a.get("firstDetectionTime")
                first_str = self._parse_date(first_time) if first_time else None

                last_day = a.get("lastDetectedDay")
                last_str = self._parse_date(last_day) if last_day else None

                anomalies.append(
                    VitalsAnomaly(
                        name=a.get("name", ""),
                        metric_set=a.get("metricSet", "").replace("MetricSet", ""),
                        dimensions=dims,
                        first_detection_time=first_str,
                        last_detected_day=last_str,
                    )
                )
            return anomalies

        except HttpError as e:
            self._logger.exception("Failed to list anomalies", error=str(e))
            raise PlayStoreClientError(f"Failed to list vitals anomalies: {e.reason}") from e

    # =========================================================================
    # Play Console Browser-Based Stats (requires OpenCLI + logged-in browser)
    # =========================================================================

    # Metric type mapping (reverse-engineered from Play Console internal API)
    # These map the URL metric names to the numeric type used in the PA RPC body.
    _CONSOLE_METRIC_TYPES: dict[str, tuple[int, int]] = {
        "install_events": (1, 1),   # INSTALL_EVENTS, COUNT
        "net_installs": (2, 1),     # NET_INSTALLS, COUNT
        "active_users": (3, 2),     # ACTIVE_USERS, UNIQUE
    }

    _OPENCLI_BIN = os.path.expanduser("~/.npm-global/bin/opencli")
    # "default" matches the session name already used by the deployed uv-tool
    # install of this server -- keep this in sync so all browser-driven tools
    # (get_search_terms, get_acquisition_funnel, this file's newer additions)
    # share one authenticated, logged-into-Play-Console browser tab instead of
    # each spinning up its own unauthenticated session.
    _OPENCLI_SESSION = "default"

    def _run_browser_js(self, js: str, timeout: int = 20) -> str:
        """Run JS in the OpenCLI automation browser and return the result string."""
        result = subprocess.run(
            [self._OPENCLI_BIN, "browser", self._OPENCLI_SESSION, "eval", js],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            raise PlayStoreClientError(f"opencli browser eval failed: {result.stderr[:200]}")
        return result.stdout.strip()

    def _fetch_console_time_series(
        self,
        developer_id: str,
        app_id: str,
        metric_type: int,
        count_type: int,
        start_year: int, start_month: int, start_day: int,
        end_year: int, end_month: int, end_day: int,
        country_codes: list[str] | None = None,
    ) -> dict:
        """Make a statspage/time_series request via the browser (bypasses service-account auth)."""
        dimensions_js = "[{'1':1}"  # always include overall
        if country_codes:
            for cc in country_codes:
                dimensions_js += f",{{'1':2,'2':'{cc}'}}"
        dimensions_js += "]"

        js = f"""
(async function() {{
  const SAPISID = document.cookie.match(/SAPISID=([^;]+)/)?.[1];
  if (!SAPISID) return JSON.stringify({{error: 'Not logged into Play Console'}});
  const ts = Date.now();
  const msgBuffer = new TextEncoder().encode(ts + ' ' + SAPISID + ' https://play.google.com');
  const hashBuffer = await crypto.subtle.digest('SHA-1', msgBuffer);
  const sha1 = Array.from(new Uint8Array(hashBuffer)).map(b=>b.toString(16).padStart(2,'0')).join('');
  const auth = 'SAPISIDHASH ' + ts + '_' + sha1;
  const DEV_ID = '{developer_id}';
  const APP_ID = '{app_id}';
  const API_KEY = 'AIzaSyBAha_rcoO_aGsmiR5fWbNfdOjqT0gXwbk';
  const httpHeaders = 'Content-Type:application/json+protobuf\\r\\nX-Goog-AuthUser:{_CONSOLE_AUTH_USER}\\r\\nAuthorization:' + auth + '\\r\\nX-Goog-Api-Key:' + API_KEY + '\\r\\n';
  const url = 'https://playconsolestatsfrontend-pa.clients6.google.com/v1/developers/' + DEV_ID + '/apps/' + APP_ID + '/statspage/time_series?$httpHeaders=' + encodeURIComponent(httpHeaders);
  const body = JSON.stringify({{'1':{{'1':{{'1':DEV_ID}},'2':{{'1':APP_ID}}}},'2':{{'1':{{'1':{start_year},'2':{start_month},'3':{start_day}}},'2':{{'1':{end_year},'2':{end_month},'3':{end_day}}}}},'4':[{{'1':{{'1':{metric_type},'2':1,'3':{count_type},'4':1}},'2':2}}],'5':1,'7':{{'1':{dimensions_js}}}}});
  const resp = await fetch(url, {{method:'POST', body:body, credentials:'include'}});
  const data = await resp.json();
  return JSON.stringify(data);
}})()
"""
        raw = self._run_browser_js(js)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise PlayStoreClientError(f"Invalid JSON from browser stats: {raw[:200]}")

    def _parse_console_series(
        self,
        data: dict,
        metric_name: str,
        dim_index: int = 0,
        country_code: str = "overall",
    ) -> ConsoleStatsResult:
        """Parse a statspage/time_series response into ConsoleStatsResult."""
        series_list = data.get("1", [])
        if dim_index >= len(series_list):
            return ConsoleStatsResult(metric=metric_name, dimension=country_code, total=0)

        series = series_list[dim_index]
        points_raw = series.get("4", {}).get("1", [])

        data_points: list[DailyStatPoint] = []
        total = 0
        for p in points_raw:
            val_obj = p.get("2", {})
            val = int(val_obj.get("2") or val_obj.get("1") or 0)
            if val == 0:
                continue
            date_obj = p.get("4", {})
            y, m, d = date_obj.get("1", 0), date_obj.get("2", 0), date_obj.get("3", 0)
            if y and m and d:
                date_str = f"{y:04d}-{m:02d}-{d:02d}"
                data_points.append(DailyStatPoint(date=date_str, value=val))
                total += val

        return ConsoleStatsResult(
            metric=metric_name,
            dimension=country_code,
            total=total,
            data_points=data_points,
        )

    def get_install_stats(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
        start_date: str,
        end_date: str,
        country_codes: list[str] | None = None,
    ) -> ConsoleInstallStats:
        """Get install statistics from Play Console via browser session.

        Requires OpenCLI to be installed and the user to be logged into
        Play Console (play.google.com/console) in the automation browser.

        developer_id and app_id are the numeric IDs visible in the Play Console
        URL: /console/u/0/developers/{developer_id}/app/{app_id}/statistics

        Args:
            package_name: App package name (for display only).
            developer_id: Numeric developer account ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD.
            country_codes: Optional list of country codes (e.g. ['US','GB']) for breakdown.

        Returns:
            ConsoleInstallStats with install events, net installs, active users,
            and optional per-country breakdown.
        """
        from datetime import date as date_cls

        def parse_date(s: str) -> tuple[int, int, int]:
            d = date_cls.fromisoformat(s)
            return d.year, d.month, d.day

        sy, sm, sd = parse_date(start_date)
        ey, em, ed = parse_date(end_date)

        self._logger.info("Fetching install stats via browser", package_name=package_name)

        # Fetch all three metrics
        install_data = self._fetch_console_time_series(
            developer_id, app_id, 1, 1, sy, sm, sd, ey, em, ed, country_codes
        )
        net_data = self._fetch_console_time_series(
            developer_id, app_id, 2, 1, sy, sm, sd, ey, em, ed
        )
        active_data = self._fetch_console_time_series(
            developer_id, app_id, 3, 2, sy, sm, sd, ey, em, ed
        )

        install_result = self._parse_console_series(install_data, "install_events", 0, "overall")
        net_result = self._parse_console_series(net_data, "net_installs", 0, "overall")
        active_result = self._parse_console_series(active_data, "active_users", 0, "overall")

        # Per-country breakdown for install events
        by_country: list[ConsoleStatsResult] = []
        if country_codes:
            for i, cc in enumerate(country_codes):
                r = self._parse_console_series(install_data, "install_events", i + 1, cc)
                by_country.append(r)

        return ConsoleInstallStats(
            package_name=package_name,
            start_date=start_date,
            end_date=end_date,
            install_events=install_result,
            net_installs=net_result,
            active_users=active_result,
            by_country=by_country,
        )

    def get_search_terms(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
        start_date: str,
        end_date: str,
    ) -> SearchTermsStats:
        """Get top search terms from Play Console via browser session.

        Calls the top_dimension_values endpoint with dimension=SEARCH_TERM.
        Requires OpenCLI with an active Play Console browser session.

        Args:
            package_name: App package name (display only).
            developer_id: Numeric developer ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD.

        Returns:
            SearchTermsStats with terms sorted by installs descending.
        """
        from datetime import date as date_cls

        def parse_date(s: str) -> tuple[int, int, int]:
            d = date_cls.fromisoformat(s)
            return d.year, d.month, d.day

        sy, sm, sd = parse_date(start_date)
        ey, em, ed = parse_date(end_date)

        self._logger.info("Fetching search terms via browser", package_name=package_name)

        # Uses getAcquisitionDetailsTableData with dimension type 2 (Search term).
        # Note: low-volume apps may only return "Other" due to Google's privacy threshold.
        js = f"""
(async function() {{
  const SAPISID = document.cookie.match(/SAPISID=([^;]+)/)?.[1];
  if (!SAPISID) return JSON.stringify({{error: 'Not logged into Play Console'}});
  const ts = Date.now();
  const msgBuffer = new TextEncoder().encode(ts + ' ' + SAPISID + ' https://play.google.com');
  const hashBuffer = await crypto.subtle.digest('SHA-1', msgBuffer);
  const sha1 = Array.from(new Uint8Array(hashBuffer)).map(b=>b.toString(16).padStart(2,'0')).join('');
  const auth = 'SAPISIDHASH ' + ts + '_' + sha1;
  const DEV_ID = '{developer_id}';
  const APP_ID = '{app_id}';
  const API_KEY = 'AIzaSyBAha_rcoO_aGsmiR5fWbNfdOjqT0gXwbk';
  const httpHeaders = 'Content-Type:application/json+protobuf\\r\\nX-Goog-AuthUser:{_CONSOLE_AUTH_USER}\\r\\nAuthorization:' + auth + '\\r\\nX-Goog-Api-Key:' + API_KEY + '\\r\\n';
  const url = 'https://playconsolestatsfrontend-pa.clients6.google.com/v1/developers/' + DEV_ID + '/apps/' + APP_ID + '/stats/acquisition:getAcquisitionDetailsTableData?$httpHeaders=' + encodeURIComponent(httpHeaders);
  const body = JSON.stringify({{'1':{{'1':{{'1':DEV_ID}},'2':{{'1':APP_ID}}}},'2':{{'1':{{'1':{sy},'2':{sm},'3':{sd}}},'2':{{'1':{ey},'2':{em},'3':{ed}}}}},'3':{{'1':2}},'5':1}});
  const resp = await fetch(url, {{method:'POST', body:body, credentials:'include'}});
  const data = await resp.json();
  return JSON.stringify(data);
}})()
"""
        raw = self._run_browser_js(js)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise PlayStoreClientError(f"Invalid JSON from browser search terms: {raw[:200]}")

        if "error" in data:
            raise PlayStoreClientError(f"Browser error: {data['error']}")

        # Response: data["1"]["3"] = list of search term rows.
        # Each row: "1"={"1": term_id, "2": display_name}, "2"={"1": visitors}, "3"={"1": installs}.
        # Row "1"."1" == "REMOVED_BY_THRESHOLDING_STORE_QUERY" means data below privacy threshold.
        terms: list[SearchTermResult] = []
        inner = data.get("1", {})
        for row in inner.get("3", []):
            label = row.get("1", {})
            term_id = label.get("1", "")
            term_display = label.get("2", term_id)
            if term_id == "REMOVED_BY_THRESHOLDING_STORE_QUERY":
                term_str = f"(other: {term_display})"
            else:
                term_str = term_display or term_id
            visitors = int(row.get("2", {}).get("1") or 0)
            installs = int(row.get("3", {}).get("1") or 0)
            if term_str:
                terms.append(SearchTermResult(term=term_str, installs=installs, store_listing_visitors=visitors))

        terms.sort(key=lambda t: t.installs, reverse=True)

        return SearchTermsStats(
            package_name=package_name,
            start_date=start_date,
            end_date=end_date,
            terms=terms,
        )

    def get_acquisition_funnel(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
        start_date: str,
        end_date: str,
    ) -> AcquisitionFunnelResult:
        """Get user acquisition funnel from Play Console via browser session.

        Calls the stats/acquisition:getAcquisitionSummary endpoint.
        Requires OpenCLI with an active Play Console browser session.

        Args:
            package_name: App package name (display only).
            developer_id: Numeric developer ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.
            start_date: Start date YYYY-MM-DD.
            end_date: End date YYYY-MM-DD.

        Returns:
            AcquisitionFunnelResult with stages: impressions → store_listing_visitors → installers → buyers.
        """
        from datetime import date as date_cls

        def parse_date(s: str) -> tuple[int, int, int]:
            d = date_cls.fromisoformat(s)
            return d.year, d.month, d.day

        sy, sm, sd = parse_date(start_date)
        ey, em, ed = parse_date(end_date)

        self._logger.info("Fetching acquisition funnel via browser", package_name=package_name)

        js = f"""
(async function() {{
  const SAPISID = document.cookie.match(/SAPISID=([^;]+)/)?.[1];
  if (!SAPISID) return JSON.stringify({{error: 'Not logged into Play Console'}});
  const ts = Date.now();
  const msgBuffer = new TextEncoder().encode(ts + ' ' + SAPISID + ' https://play.google.com');
  const hashBuffer = await crypto.subtle.digest('SHA-1', msgBuffer);
  const sha1 = Array.from(new Uint8Array(hashBuffer)).map(b=>b.toString(16).padStart(2,'0')).join('');
  const auth = 'SAPISIDHASH ' + ts + '_' + sha1;
  const DEV_ID = '{developer_id}';
  const APP_ID = '{app_id}';
  const API_KEY = 'AIzaSyBAha_rcoO_aGsmiR5fWbNfdOjqT0gXwbk';
  const httpHeaders = 'Content-Type:application/json+protobuf\\r\\nX-Goog-AuthUser:{_CONSOLE_AUTH_USER}\\r\\nAuthorization:' + auth + '\\r\\nX-Goog-Api-Key:' + API_KEY + '\\r\\n';
  const url = 'https://playconsolestatsfrontend-pa.clients6.google.com/v1/developers/' + DEV_ID + '/apps/' + APP_ID + '/stats/acquisition:getAcquisitionSummary?$httpHeaders=' + encodeURIComponent(httpHeaders);
  const body = JSON.stringify({{'1':{{'1':{{'1':DEV_ID}},'2':{{'1':APP_ID}}}},'2':{{'1':{{'1':{sy},'2':{sm},'3':{sd}}},'2':{{'1':{ey},'2':{em},'3':{ed}}}}}}});
  const resp = await fetch(url, {{method:'POST', body:body, credentials:'include'}});
  const data = await resp.json();
  return JSON.stringify(data);
}})()
"""
        raw = self._run_browser_js(js)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise PlayStoreClientError(f"Invalid JSON from browser acquisition funnel: {raw[:200]}")

        if "error" in data:
            raise PlayStoreClientError(f"Browser error: {data['error']}")

        # Response structure (from live reverse-engineering):
        #   "1" = array of traffic sources: [overall, STORE_SEARCH, STORE_BROWSE, DEEPLINK, ...]
        #         each: "1"."1"=source_id, "2"."1"=install_count
        #   "2" = conversion summary:
        #         "2"."1"."1" = store_listing_visitors (total)
        #         "2"."2"."1" = installers (total)
        #         "2"."3"."1" = conversion_rate (float)
        # We build a 2-stage funnel from "2" plus the traffic-source breakdown from "1".
        summary = data.get("2", {})
        visitors_val = int(summary.get("1", {}).get("1") or 0)
        installers_val = int(summary.get("2", {}).get("1") or 0)
        conversion_val = float(summary.get("3", {}).get("1") or 0.0)

        stages: list[AcquisitionFunnelStage] = [
            AcquisitionFunnelStage(stage="store_listing_visitors", value=visitors_val, conversion_rate=0.0),
            AcquisitionFunnelStage(stage="installers", value=installers_val, conversion_rate=round(conversion_val, 4)),
        ]

        # Append traffic-source breakdown as additional pseudo-stages (source@installs).
        source_map = {"STORE_SEARCH": "search", "STORE_BROWSE": "explore", "DEEPLINK": "ads_referral"}
        for src_item in data.get("1", []):
            src_id = src_item.get("1", {}).get("1", "")
            src_count = int(src_item.get("2", {}).get("1") or 0)
            if src_id and src_id != "@OVERALL@":
                label = source_map.get(src_id, src_id.lower())
                conv = round(src_count / installers_val, 4) if installers_val > 0 else 0.0
                stages.append(AcquisitionFunnelStage(stage=f"src:{label}", value=src_count, conversion_rate=conv))

        return AcquisitionFunnelResult(
            package_name=package_name,
            start_date=start_date,
            end_date=end_date,
            stages=stages,
        )

    # =========================================================================
    # Custom Store Listings (CSL) and Store Listing Experiments (A/B tests)
    #
    # Neither has an Android Publisher API. Both are read from Play Console's
    # internal JSON-protobuf RPCs, issued with SAPISIDHASH from the logged-in
    # OpenCLI page (same transport as the acquisition-funnel calls above):
    #
    #   POST .../storelistings/custom/overview:startupData
    #   POST .../storelistingexperiments/overview:startupData
    #
    # Request body (both): {"2":{"1":{"1":"<developer_id>"},"2":{"1":"<app_id>"}}}
    # A 200 whose payload decodes to the known page shape with no repeated
    # item field is a confirmed empty list. Any other shape, a non-200, or a
    # missing login raises PlayStoreClientError instead of returning [].
    #
    # `_decode_protobuf_generic` is a schema-less wire walker. Field numbers
    # below were checked against the live JuJuBit overview responses on
    # 2026-09-28, plus one saved experiments fixture from 2026-07-02.
    # =========================================================================

    def _run_opencli_cli(self, args: list[str], timeout: int = 30) -> str:
        """Run an arbitrary `opencli browser <session> <args...>` command and return stdout."""
        result = subprocess.run(
            [self._OPENCLI_BIN, "browser", self._OPENCLI_SESSION, *args],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            raise PlayStoreClientError(f"opencli browser {' '.join(args)} failed: {result.stderr[:300]}")
        return result.stdout.strip()

    @staticmethod
    def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
        result = 0
        shift = 0
        while True:
            if pos >= len(buf) or shift >= 64:
                raise PlayStoreClientError(
                    "protobuf varint 被截断。拒绝返回不完整的解析结果。"
                )
            b = buf[pos]
            result |= (b & 0x7F) << shift
            pos += 1
            if not (b & 0x80):
                return result, pos
            shift += 7

    @classmethod
    def _decode_protobuf_generic(
        cls,
        buf: bytes,
        message_paths: frozenset[tuple[int, ...]] | None = None,
        path: tuple[int, ...] = (),
    ) -> dict[int, list[Any]]:
        """Schema-less protobuf wire-format decode.

        Returns {field_number: [value, ...]} (repeated fields collect all
        occurrences in order). Length-delimited fields are returned as a
        decoded UTF-8 string if printable, else recursively decoded as a
        nested message if that succeeds, else raw bytes.

        Unknown wire types, field number 0, truncated varints, and
        length/fixed fields that run past the buffer raise
        PlayStoreClientError. A length-delimited chunk that is not a message
        still falls back to raw bytes; that fallback does not apply to the
        buffer this method was asked to decode.
        """
        fields: dict[int, list[Any]] = {}
        pos = 0
        while pos < len(buf):
            tag, pos = cls._decode_varint(buf, pos)
            field_num = tag >> 3
            wire_type = tag & 0x7
            if field_num == 0:
                raise PlayStoreClientError(
                    "protobuf 字段号为 0。拒绝返回不完整的解析结果。"
                )
            if wire_type == 0:
                val, pos = cls._decode_varint(buf, pos)
            elif wire_type == 2:
                length, pos = cls._decode_varint(buf, pos)
                if length < 0 or pos + length > len(buf):
                    raise PlayStoreClientError(
                        f"protobuf 字段 {field_num} 的长度 {length} 超出剩余字节。"
                        "拒绝返回不完整的解析结果。"
                    )
                chunk = buf[pos:pos + length]
                pos += length
                val = None
                current_path = (*path, field_num)
                # An empty length-delimited value is both a valid empty message
                # and an empty string. The report contract identifies which
                # observed paths are messages; other callers keep old behavior.
                if not chunk and message_paths and current_path in message_paths:
                    val = {}
                try:
                    s = chunk.decode("utf-8")
                    if val is None and s.isprintable():
                        val = s
                except UnicodeDecodeError:
                    pass
                if val is None:
                    try:
                        val = cls._decode_protobuf_generic(
                            chunk, message_paths=message_paths, path=current_path
                        ) if chunk else {}
                    except PlayStoreClientError:
                        val = _ProtoRawChunk(chunk)
            elif wire_type in (1, 5):
                need = 8 if wire_type == 1 else 4
                if pos + need > len(buf):
                    raise PlayStoreClientError(
                        f"protobuf 字段 {field_num} 的 fixed{need * 8} 剩余字节不足。"
                        "拒绝返回不完整的解析结果。"
                    )
                val = buf[pos:pos + need]
                pos += need
            else:
                raise PlayStoreClientError(
                    f"protobuf 出现非法 wire type {wire_type}（字段 {field_num}）。"
                    "拒绝返回不完整的解析结果。"
                )
            fields.setdefault(field_num, []).append(val)
        return fields

    _CONSOLE_API_KEY = "AIzaSyBAha_rcoO_aGsmiR5fWbNfdOjqT0gXwbk"
    _CSL_STARTUP_RPC = (
        "https://playconsoleapps-pa.clients6.google.com/v1/developers/apps/"
        "storelistings/custom/overview:startupData"
    )
    _CSL_STARTUP_TYPE = (
        "type.googleapis.com/play.console.apps.api.storelistings."
        "CustomStoreListingsOverviewPageStartupData"
    )
    _CSL_PAGE_FIELDS = frozenset({1, 5, 6, 7, 10})
    _EXPERIMENTS_STARTUP_RPC = (
        "https://playconsoleapps-pa.clients6.google.com/v1/developers/apps/"
        "storelistingexperiments/overview:startupData"
    )
    _EXPERIMENTS_STARTUP_DATA_TYPE = (
        "type.googleapis.com/play.console.apps.api.storelistingexperiments."
        "ExperimentOverviewPageStartupDataResponse"
    )
    _EXPERIMENTS_PAGE_FIELDS = frozenset({1, 4, 5})
    _EXPERIMENT_REPORT_RPC = (
        "https://playconsoleapps-pa.clients6.google.com/v1/developers/apps/"
        "storelistingexperiments/report:startupData"
    )
    _EXPERIMENT_REPORT_TYPE = (
        "type.googleapis.com/play.console.apps.api.storelistingexperiments."
        "ExperimentReportPageStartupDataResponse"
    )
    # Top-level fields of ExperimentReportPageStartupDataResponse seen on the
    # 2026-09-28 JuJuBit details response: 2 result, 4 metadata, 5 treatments,
    # 7 iconsUniform, 8 validAppName, 9 control.
    _EXPERIMENT_REPORT_PAGE_FIELDS = frozenset({2, 4, 5, 7, 8, 9})
    # Contract v3 C3: message paths observed in the saved report, including
    # ancestors of the values that flow into variants and image URLs.
    _EXPERIMENT_REPORT_MESSAGE_PATHS = frozenset({
        (2,), (2, 3), (4,), (4, 1), (4, 7), (5,), (5, 6),
        (5, 6, 1), (9,), (9, 4), (9, 5), (9, 6), (9, 6, 1),
    })

    @staticmethod
    def _require_console_numeric_id(value: str, label: str) -> str:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            value = str(value)
        if not isinstance(value, str) or not value.isdigit():
            raise PlayStoreClientError(
                f"{label} 必须是 Play Console URL 里的数字 id，收到 {value!r}。"
                "空列表不会当作成功。"
            )
        return value

    @staticmethod
    def _proto_field(message: Any, field: int) -> Any:
        if not isinstance(message, dict):
            return None
        values = message.get(field)
        if not values:
            return None
        return values[0]

    @classmethod
    def _proto_path(cls, message: Any, *fields: int) -> Any:
        current = message
        for field in fields:
            current = cls._proto_field(current, field)
            if current is None:
                return None
        return current

    @staticmethod
    def _proto_timestamp(message: Any) -> str | None:
        if not isinstance(message, dict):
            return None
        seconds = message.get(1, [None])[0]
        if not isinstance(seconds, int):
            return None
        from datetime import datetime, timezone

        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()

    @staticmethod
    def _proto_double(value: Any) -> float | None:
        import struct

        raw: bytes | None = None
        if isinstance(value, (bytes, bytearray)) and len(value) == 8:
            raw = bytes(value)
        elif isinstance(value, str):
            try:
                decoded = bytes.fromhex(value)
            except ValueError:
                decoded = b""
            if len(decoded) == 8:
                raw = decoded
        if raw is None:
            return None
        return struct.unpack("<d", raw)[0]

    @classmethod
    def _startup_payload_b64(cls, response: dict[str, Any], expected_type: str, what: str) -> str:
        wrapper = response.get("1") if isinstance(response, dict) else None
        if not isinstance(wrapper, dict):
            raise PlayStoreClientError(
                f"{what} 响应不是预期的 startupData 信封（缺少字段 1）。"
                "拒绝返回空列表。"
            )
        actual_type = wrapper.get("1")
        if actual_type != expected_type:
            raise PlayStoreClientError(
                f"{what} 响应类型不符：期望 {expected_type}，实际 {actual_type!r}。"
                "拒绝返回空列表。"
            )
        payload = wrapper.get("2")
        if not isinstance(payload, str) or not payload:
            raise PlayStoreClientError(
                f"{what} 响应没有可解码的 protobuf 载荷。拒绝返回空列表。"
            )
        return payload

    @classmethod
    def _decode_startup_payload(cls, payload_b64: str, what: str) -> dict[int, list[Any]]:
        try:
            raw = base64.b64decode(payload_b64, validate=True)
            decoded = cls._decode_protobuf_generic(raw)
        except PlayStoreClientError:
            raise
        except Exception as exc:
            raise PlayStoreClientError(f"{what} protobuf 无法解码。拒绝返回空列表。") from exc
        if not isinstance(decoded, dict):
            raise PlayStoreClientError(f"{what} protobuf 解码结果不是消息。拒绝返回空列表。")
        return decoded

    @staticmethod
    def _parse_startup_rpc_envelope(raw: str, rpc_name: str) -> dict[str, Any]:
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PlayStoreClientError(
                f"Play Console RPC {rpc_name} 没有返回 JSON。浏览器输出：{raw[:200]}"
            ) from exc
        if not isinstance(envelope, dict):
            raise PlayStoreClientError(f"Play Console RPC {rpc_name} 返回了非对象 JSON。")
        return envelope

    @staticmethod
    def _console_tab_needs_navigation(envelope: dict[str, Any]) -> bool:
        error = envelope.get("error")
        return isinstance(error, str) and "不在 Play Console" in error

    # `opencli browser open` on Play Console often never returns, even after
    # document.readyState is already "complete", and a stuck open blocks later
    # evals on the same session. Move the tab with location.assign instead.
    _CONSOLE_NAV_BUDGET_S = 30.0
    _CONSOLE_PROBE_TIMEOUT_S = 3
    _CONSOLE_POLL_INTERVAL_S = 0.4
    _CONSOLE_PROBE_JS = """
(() => JSON.stringify({
  consoleProbe: 1,
  href: String(location.href || '').slice(0, 300),
  readyState: String(document.readyState || ''),
  hasSapisid: /SAPISID=([^;]+)/.test(document.cookie || '')
}))()
"""

    @staticmethod
    def _console_probe_ready(probe: dict[str, Any] | None) -> bool:
        if not isinstance(probe, dict):
            return False
        href = probe.get("href")
        return (
            isinstance(href, str)
            and href.startswith("https://play.google.com/")
            and probe.get("readyState") == "complete"
            and probe.get("hasSapisid") is True
        )

    def _probe_opencli_page(self) -> dict[str, Any] | None:
        try:
            raw = self._run_browser_js(
                self._CONSOLE_PROBE_JS, timeout=self._CONSOLE_PROBE_TIMEOUT_S
            )
        except (subprocess.TimeoutExpired, PlayStoreClientError):
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _assign_opencli_location(self, url: str) -> None:
        js = f"location.assign({json.dumps(url)}); 'ok'"
        try:
            self._run_browser_js(js, timeout=self._CONSOLE_PROBE_TIMEOUT_S)
        except (subprocess.TimeoutExpired, PlayStoreClientError):
            return

    def _raise_console_navigation_timeout(self, app_list_url: str, probe: dict[str, Any] | None) -> None:
        href = ""
        ready = ""
        has_sapisid = None
        if isinstance(probe, dict):
            href_value = probe.get("href")
            ready_value = probe.get("readyState")
            href = href_value if isinstance(href_value, str) else ""
            ready = ready_value if isinstance(ready_value, str) else ""
            has_sapisid = probe.get("hasSapisid")
        where = href or "未知"
        ready_label = ready or "unknown"
        on_console = href.startswith("https://play.google.com/")
        if on_console and has_sapisid is not True:
            raise PlayStoreClientError(
                "OpenCLI 浏览器未登录 Play Console"
                f"（已打开 {where}，readyState={ready_label}，没有 SAPISID）。"
                "请在 OpenCLI default 会话登录 Play Console 后重试。空列表不会当作成功。"
            )
        raise PlayStoreClientError(
            "OpenCLI 浏览器不在 Play Console"
            f"（等待跳转到 {app_list_url} 超过 {int(self._CONSOLE_NAV_BUDGET_S)} 秒，"
            f"当前页面 {where}，readyState={ready_label}）。"
            "请确认 default 会话已登录且没有卡住的对话框，然后重试。空列表不会当作成功。"
        )

    def _ensure_opencli_on_play_console(self, app_list_url: str) -> None:
        """Poll until the OpenCLI tab is a loaded, logged-in Play Console page.

        Does not call ``opencli browser open``. A single eval timeout is treated
        as "not ready yet" and the loop continues until the budget is spent.
        """
        deadline = time.monotonic() + self._CONSOLE_NAV_BUDGET_S
        probe = self._probe_opencli_page()
        if self._console_probe_ready(probe):
            return
        self._assign_opencli_location(app_list_url)
        while time.monotonic() < deadline:
            probe = self._probe_opencli_page()
            if self._console_probe_ready(probe):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self._CONSOLE_POLL_INTERVAL_S, remaining))
        self._raise_console_navigation_timeout(app_list_url, probe)

    def _play_console_startup_rpc(
        self,
        url: str,
        developer_id: str,
        app_id: str,
        *,
        body: dict[str, Any] | None = None,
        failure_noun: str = "空列表",
    ) -> dict[str, Any]:
        """POST one read-only Play Console startupData RPC from the logged-in page.

        ``body`` defaults to the overview app reference
        ``{"2":{"1":{"1":developer_id},"2":{"1":app_id}}}``. Callers that pass
        ``body`` still need numeric developer and app ids for the login recovery
        navigation.
        """
        developer_id = self._require_console_numeric_id(developer_id, "developer-id")
        app_id = self._require_console_numeric_id(app_id, "app-id")
        rpc_name = url.split("/developers/apps/", 1)[-1]
        if body is None:
            body = {"2": {"1": {"1": developer_id}, "2": {"1": app_id}}}
        body_json = json.dumps(body, separators=(",", ":"))
        js = f"""
(async function() {{
  const href = String(location.href || '');
  if (!href.startsWith('https://play.google.com/')) {{
    return JSON.stringify({{error: 'OpenCLI 浏览器不在 Play Console 页面', href: href.slice(0, 160)}});
  }}
  const SAPISID = document.cookie.match(/SAPISID=([^;]+)/)?.[1];
  if (!SAPISID) return JSON.stringify({{error: 'OpenCLI 浏览器未登录 Play Console'}});
  const ts = Date.now();
  const msgBuffer = new TextEncoder().encode(ts + ' ' + SAPISID + ' https://play.google.com');
  const hashBuffer = await crypto.subtle.digest('SHA-1', msgBuffer);
  const sha1 = Array.from(new Uint8Array(hashBuffer)).map(b => b.toString(16).padStart(2, '0')).join('');
  const auth = 'SAPISIDHASH ' + ts + '_' + sha1;
  const httpHeaders = 'Content-Type:application/json+protobuf\\r\\nX-Goog-AuthUser:{_CONSOLE_AUTH_USER}\\r\\nAuthorization:' + auth + '\\r\\nX-Goog-Api-Key:{self._CONSOLE_API_KEY}\\r\\n';
  const url = '{url}?$httpHeaders=' + encodeURIComponent(httpHeaders);
  const resp = await fetch(url, {{method: 'POST', body: {json.dumps(body_json)}, credentials: 'include'}});
  const text = await resp.text();
  return JSON.stringify({{httpStatus: resp.status, body: text.slice(0, 2000000)}});
}})()
"""
        raw = self._run_browser_js(js, timeout=45)
        envelope = self._parse_startup_rpc_envelope(raw, rpc_name)
        if self._console_tab_needs_navigation(envelope):
            app_list = (
                "https://play.google.com/console/u/0/developers/"
                f"{developer_id}/app-list"
            )
            self._ensure_opencli_on_play_console(app_list)
            raw = self._run_browser_js(js, timeout=45)
            envelope = self._parse_startup_rpc_envelope(raw, rpc_name)
        if envelope.get("error"):
            href = envelope.get("href")
            extra = f"（当前页面 {href}）" if href else ""
            raise PlayStoreClientError(f"{envelope['error']}{extra}")
        status = envelope.get("httpStatus")
        response_text = envelope.get("body")
        if status != 200 or not isinstance(response_text, str):
            detail = response_text if isinstance(response_text, str) else ""
            http_status = status if isinstance(status, int) and not isinstance(status, bool) else None
            raise PlayStoreClientError(
                f"Play Console RPC {rpc_name} 失败，HTTP {status}，app-id {app_id}。"
                f"{detail[:300]} 这不是{failure_noun}。",
                status=http_status,
            )
        try:
            parsed = json.loads(response_text)
        except json.JSONDecodeError as exc:
            raise PlayStoreClientError(
                f"Play Console RPC {rpc_name} 的响应体不是 JSON：{response_text[:200]}"
            ) from exc
        if not isinstance(parsed, dict):
            raise PlayStoreClientError(f"Play Console RPC {rpc_name} 的响应体不是 JSON 对象。")
        return parsed

    @classmethod
    def _csl_targeting(cls, item: dict[int, list[Any]]) -> tuple[str | None, str | None]:
        block = cls._proto_field(item, 3)
        if not isinstance(block, dict):
            return None, None
        countries = block.get(1) or []
        if countries and all(isinstance(code, str) and code for code in countries):
            return "country", ",".join(countries)
        slug = cls._proto_path(block, 3, 3)
        if isinstance(slug, str) and slug:
            return "url", slug
        return None, None

    @classmethod
    def parse_custom_store_listings_startup(
        cls,
        response: dict[str, Any],
        package_name: str,
        developer_id: str,
        app_id: str,
    ) -> CustomStoreListingsResult:
        """Parse a ``custom/overview:startupData`` JSON body. No browser calls."""
        developer_id = cls._require_console_numeric_id(developer_id, "developer-id")
        app_id = cls._require_console_numeric_id(app_id, "app-id")
        decoded = cls._decode_startup_payload(
            cls._startup_payload_b64(response, cls._CSL_STARTUP_TYPE, "CSL overview"),
            "CSL overview",
        )
        unknown = set(decoded) - cls._CSL_PAGE_FIELDS
        if unknown:
            raise PlayStoreClientError(
                f"CSL overview 出现未识别字段 {sorted(unknown)}。拒绝返回可能不完整的列表。"
            )
        if 1 not in decoded:
            if not (set(decoded) & (cls._CSL_PAGE_FIELDS - {1})):
                raise PlayStoreClientError(
                    "CSL overview 解码后没有列表字段，也没有页面级字段，无法确认数量为 0。"
                )
            return CustomStoreListingsResult(package_name=package_name, listings=[])

        items = decoded.get(1) or []
        if not isinstance(items, list):
            raise PlayStoreClientError("CSL overview 的列表字段不是重复消息。")
        listings: list[CustomStoreListingSummary] = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise PlayStoreClientError(f"CSL overview 第 {index} 条不是消息。")
            listing_id_raw = cls._proto_path(item, 1, 3, 1)
            name = cls._proto_field(item, 2)
            if not isinstance(name, str) or not name:
                raise PlayStoreClientError(
                    f"CSL overview 第 {index} 条缺少内部名称。拒绝返回部分列表。"
                )
            if not isinstance(listing_id_raw, (str, int)) or isinstance(listing_id_raw, bool):
                raise PlayStoreClientError(
                    f"CSL overview 第 {index} 条（{name}）缺少 listing_id。拒绝返回部分列表。"
                )
            listing_id = str(listing_id_raw)
            if not listing_id.isdigit():
                raise PlayStoreClientError(
                    f"CSL overview 第 {index} 条（{name}）的 listing_id 不是数字：{listing_id!r}。"
                )
            status_code = cls._proto_field(item, 5)
            if status_code is not None and not isinstance(status_code, int):
                raise PlayStoreClientError(
                    f"CSL overview 第 {index} 条（{name}）的状态字段不是整数。"
                )
            targeting_type, targeting = cls._csl_targeting(item)
            listings.append(
                CustomStoreListingSummary(
                    name=name,
                    listing_id=listing_id,
                    edit_url=(
                        "https://play.google.com/console/u/0/developers/"
                        f"{developer_id}/app/{app_id}/custom-store-listings/{listing_id}"
                    ),
                    status="live" if status_code == 1 else None,
                    status_code=status_code if isinstance(status_code, int) else None,
                    targeting_type=targeting_type,
                    targeting=targeting,
                )
            )
        ids = [item.listing_id for item in listings]
        if len(ids) != len(set(ids)):
            raise PlayStoreClientError("CSL overview 里 listing_id 有重复。拒绝返回这份列表。")
        return CustomStoreListingsResult(package_name=package_name, listings=listings)

    @classmethod
    def _experiment_from_message(cls, exp_msg: dict[int, list[Any]], index: int) -> StoreListingExperimentSummary:
        exp_id = ""
        id_value = cls._proto_path(exp_msg, 1, 3, 1)
        if isinstance(id_value, (str, int)) and not isinstance(id_value, bool):
            exp_id = str(id_value)
        name = cls._proto_field(exp_msg, 2)
        if not exp_id or not isinstance(name, str) or not name:
            raise PlayStoreClientError(
                f"实验 overview 第 {index} 条缺少 experiment_id 或名称。拒绝返回部分列表。"
            )
        status = cls._proto_field(exp_msg, 3)
        dimension = cls._proto_field(exp_msg, 4)
        locale = cls._proto_path(exp_msg, 5, 4)
        if locale is None:
            locale = ""
        if not isinstance(locale, str):
            raise PlayStoreClientError(f"实验 overview 第 {index} 条（{name}）的语言字段不是字符串。")
        if status is not None and not isinstance(status, int):
            raise PlayStoreClientError(f"实验 overview 第 {index} 条（{name}）的状态字段不是整数。")
        if dimension is not None and not isinstance(dimension, int):
            raise PlayStoreClientError(f"实验 overview 第 {index} 条（{name}）的 dimension 字段不是整数。")
        return StoreListingExperimentSummary(
            experiment_id=exp_id,
            name=name,
            locale=locale,
            dimension_type=dimension if isinstance(dimension, int) else None,
            status_code=status if isinstance(status, int) else None,
            start_timestamp=cls._proto_timestamp(cls._proto_field(exp_msg, 7)),
            overview_field_18_timestamp=cls._proto_timestamp(cls._proto_field(exp_msg, 18)),
            traffic_split=cls._proto_double(cls._proto_field(exp_msg, 10)),
        )

    @classmethod
    def parse_store_listing_experiments_startup(
        cls,
        response: dict[str, Any],
        package_name: str,
    ) -> StoreListingExperimentsResult:
        """Parse an experiments ``overview:startupData`` JSON body. No browser calls."""
        decoded = cls._decode_startup_payload(
            cls._startup_payload_b64(response, cls._EXPERIMENTS_STARTUP_DATA_TYPE, "实验 overview"),
            "实验 overview",
        )
        unknown = set(decoded) - cls._EXPERIMENTS_PAGE_FIELDS
        if unknown:
            raise PlayStoreClientError(
                f"实验 overview 出现未识别字段 {sorted(unknown)}。拒绝返回可能不完整的列表。"
            )
        if 1 not in decoded:
            if not (set(decoded) & (cls._EXPERIMENTS_PAGE_FIELDS - {1})):
                raise PlayStoreClientError(
                    "实验 overview 解码后没有列表字段，也没有页面级字段，无法确认数量为 0。"
                )
            return StoreListingExperimentsResult(package_name=package_name, experiments=[])

        items = decoded.get(1) or []
        if not isinstance(items, list):
            raise PlayStoreClientError("实验 overview 的列表字段不是重复消息。")
        experiments = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise PlayStoreClientError(f"实验 overview 第 {index} 条不是消息。")
            experiments.append(cls._experiment_from_message(item, index))
        ids = [item.experiment_id for item in experiments]
        if len(ids) != len(set(ids)):
            raise PlayStoreClientError("实验 overview 里 experiment_id 有重复。拒绝返回这份列表。")
        return StoreListingExperimentsResult(package_name=package_name, experiments=experiments)

    def get_custom_store_listings(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
    ) -> CustomStoreListingsResult:
        """List Custom Store Listings via the Play Console internal read RPC.

        Requires OpenCLI session ``default`` already logged into Play Console.
        Does not open each listing. Language is not in this overview payload.

        Args:
            package_name: App package name (display only).
            developer_id: Numeric developer ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.

        Returns:
            CustomStoreListingsResult. An empty list means the RPC confirmed zero CSLs.
        """
        response = self._play_console_startup_rpc(self._CSL_STARTUP_RPC, developer_id, app_id)
        return self.parse_custom_store_listings_startup(
            response, package_name, developer_id, app_id
        )

    def get_store_listing_experiments(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
    ) -> StoreListingExperimentsResult:
        """List Store Listing Experiments via the Play Console internal read RPC.

        The experiments overview URL currently redirects to the developer home,
        so this does not scrape that page or wait on network capture. It POSTs
        ``overview:startupData`` from whatever logged-in Play Console page is open.

        Args:
            package_name: App package name (display only).
            developer_id: Numeric developer ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.

        Returns:
            StoreListingExperimentsResult. An empty list means the RPC confirmed
            zero experiments.
        """
        response = self._play_console_startup_rpc(
            self._EXPERIMENTS_STARTUP_RPC, developer_id, app_id
        )
        return self.parse_store_listing_experiments_startup(response, package_name)

    @staticmethod
    def _require_experiment_id(experiment_id: str) -> str:
        if isinstance(experiment_id, int) and not isinstance(experiment_id, bool) and experiment_id >= 0:
            experiment_id = str(experiment_id)
        if not isinstance(experiment_id, str) or not experiment_id.isdigit():
            raise PlayStoreClientError(
                f"experiment-id 必须是纯数字，收到 {experiment_id!r}。拒绝返回空报告。"
            )
        return experiment_id

    @classmethod
    def _report_variant(cls, variant: Any, index: int) -> tuple[str | None, int]:
        if not isinstance(variant, dict):
            raise PlayStoreClientError(f"实验报告第 {index} 个变体不是消息。拒绝返回空报告。")
        name = cls._proto_field(variant, 3)
        if name is None:
            label: str | None = None
        elif isinstance(name, str) and name:
            label = name
        else:
            raise PlayStoreClientError(
                f"实验报告第 {index} 个变体的名称字段不是字符串。拒绝返回空报告。"
            )
        fraction = cls._proto_double(cls._proto_field(variant, 4))
        if fraction is None or not math.isfinite(fraction) or not 0 <= fraction <= 1:
            raise PlayStoreClientError(
                f"实验报告第 {index} 个变体的受众占比无效。拒绝返回空报告。"
            )
        return label, int(round(fraction * 100))

    @classmethod
    def _report_image_urls(cls, value: Any) -> list[str]:
        """https URLs stored as protobuf strings, in wire order.

        A byte-level scan would swallow the next tag when that byte is also a
        URL character. Walking the decoded strings keeps each URL intact.
        """
        found: list[str] = []
        if isinstance(value, str):
            if value.startswith("https://"):
                found.append(value)
        elif isinstance(value, dict):
            for items in value.values():
                if isinstance(items, list):
                    for item in items:
                        found.extend(cls._report_image_urls(item))
        return list(dict.fromkeys(found))

    @classmethod
    def _report_strings(cls, raw: bytes, decoded: dict[int, list[Any]]) -> tuple[list[str], list[str]]:
        image_urls = cls._report_image_urls(decoded)
        text_runs = re.findall(rb"[ -~]{12,}", raw)
        unique_texts = list(dict.fromkeys(item.decode("ascii", errors="ignore") for item in text_runs))
        unique_texts.sort(key=len, reverse=True)
        return image_urls, unique_texts[:50]

    @classmethod
    def _validate_report_wire_types(
        cls, message: dict[int, list[Any]], path: tuple[int, ...] = ()
    ) -> None:
        """Check observed message types and confine raw text to field 9/3."""
        for field, items in message.items():
            current = (*path, field)
            for item in items:
                if current == (5,) and not isinstance(item, dict):
                    raise PlayStoreClientError(
                        "实验报告 treatment 不是消息。拒绝返回残缺报告。"
                    )
                if current in ((2,), (4,)) and not isinstance(item, dict):
                    raise PlayStoreClientError(
                        f"实验报告路径 {current[0]} 不是消息。拒绝返回残缺报告。"
                    )
                if isinstance(item, _ProtoRawChunk) and current != (9, 3):
                    raise PlayStoreClientError(
                        "实验报告内有无法解码的子消息。拒绝返回残缺报告。"
                    )
                if current in cls._EXPERIMENT_REPORT_MESSAGE_PATHS and not isinstance(item, dict):
                    raise PlayStoreClientError(
                        f"实验报告路径 {'/'.join(map(str, current))} 不是消息。拒绝返回残缺报告。"
                    )
                if isinstance(item, dict):
                    cls._validate_report_wire_types(item, current)

    @classmethod
    def parse_experiment_report_startup(
        cls,
        response: dict[str, Any],
        experiment_id: str,
    ) -> ExperimentReportRaw:
        """Parse a ``report:startupData`` JSON body. No browser calls."""
        experiment_id = cls._require_experiment_id(experiment_id)
        payload_b64 = cls._startup_payload_b64(
            response, cls._EXPERIMENT_REPORT_TYPE, "实验报告"
        )
        try:
            raw = base64.b64decode(payload_b64, validate=True)
            decoded = cls._decode_protobuf_generic(
                raw, message_paths=cls._EXPERIMENT_REPORT_MESSAGE_PATHS
            )
        except PlayStoreClientError:
            raise
        except Exception as exc:
            raise PlayStoreClientError("实验报告 protobuf 无法解码。拒绝返回空报告。") from exc
        if not isinstance(decoded, dict):
            raise PlayStoreClientError("实验报告 protobuf 解码结果不是消息。拒绝返回空报告。")
        unknown = set(decoded) - cls._EXPERIMENT_REPORT_PAGE_FIELDS
        if unknown:
            raise PlayStoreClientError(
                f"实验报告出现未识别字段 {sorted(unknown)}。拒绝返回空报告。"
            )
        cls._validate_report_wire_types(decoded)
        metadata = cls._proto_field(decoded, 4)
        result = cls._proto_field(decoded, 2)
        if not isinstance(metadata, dict) or not isinstance(result, dict):
            raise PlayStoreClientError("实验报告缺少 metadata 或 result。拒绝返回空报告。")
        name = cls._proto_field(metadata, 2)
        if not isinstance(name, str) or not name:
            raise PlayStoreClientError("实验报告缺少实验名称。拒绝返回空报告。")
        metadata_id = cls._proto_path(metadata, 1, 3, 1)
        result_id = cls._proto_field(result, 1)
        if isinstance(metadata_id, int) and not isinstance(metadata_id, bool):
            metadata_id = str(metadata_id)
        if isinstance(result_id, int) and not isinstance(result_id, bool):
            result_id = str(result_id)
        if metadata_id != experiment_id or result_id != experiment_id:
            raise PlayStoreClientError(
                "实验报告里的 experiment id 与请求不一致"
                f"（metadata {metadata_id!r}，result {result_id!r}，请求 {experiment_id}）。"
                "拒绝返回空报告。"
            )
        status_code = cls._proto_field(metadata, 3)
        dimension_type = cls._proto_field(metadata, 4)
        if not isinstance(status_code, int) or isinstance(status_code, bool):
            raise PlayStoreClientError("实验报告缺少状态字段。拒绝返回空报告。")
        if not isinstance(dimension_type, int) or isinstance(dimension_type, bool):
            raise PlayStoreClientError("实验报告缺少 experiment type 字段。拒绝返回空报告。")
        start_timestamp = cls._proto_timestamp(cls._proto_field(metadata, 7))
        if start_timestamp is None:
            raise PlayStoreClientError("实验报告缺少开始时间。拒绝返回空报告。")
        variant_msgs = result.get(3) or []
        if not isinstance(variant_msgs, list) or not variant_msgs:
            raise PlayStoreClientError("实验报告没有变体行。拒绝返回空报告。")
        labeled = [cls._report_variant(item, index) for index, item in enumerate(variant_msgs)]
        missing = [label for label, _percent in labeled if label is None]
        if len(missing) == len(labeled):
            raise PlayStoreClientError("实验报告所有变体都无名称。拒绝返回残缺报告。")
        if len(missing) > 1:
            raise PlayStoreClientError(
                "实验报告有多行没有变体名称，无法对应详情页的 Current listing。拒绝返回空报告。"
            )
        variants: list[ExperimentReportVariant] = []
        for label, percent in labeled:
            variants.append(
                ExperimentReportVariant(
                    name=label or "Current listing",
                    audience_percent=percent,
                )
            )
        image_urls, text_strings = cls._report_strings(raw, decoded)
        if not image_urls and not text_strings:
            raise PlayStoreClientError("实验报告解码后没有图片 URL，也没有可读文本。拒绝返回空报告。")
        return ExperimentReportRaw(
            experiment_id=experiment_id,
            image_urls=image_urls,
            text_strings=text_strings,
            name=name,
            status_code=status_code,
            start_timestamp=start_timestamp,
            dimension_type=dimension_type,
            variants=variants,
        )

    def get_experiment_report_raw(
        self,
        package_name: str,
        developer_id: str,
        app_id: str,
        experiment_id: str,
    ) -> ExperimentReportRaw:
        """Fetch one experiment report via the Play Console internal read RPC.

        The old report URL redirects to the developer home and never issues
        ``report:startupData``. This POSTs that read-only RPC from whatever
        logged-in Play Console page is open. The request body is the page
        startup oneof field 6, a store listing experiment reference.

        Args:
            package_name: App package name (display only).
            developer_id: Numeric developer ID from Play Console URL.
            app_id: Numeric app ID from Play Console URL.
            experiment_id: Numeric experiment id (from get_store_listing_experiments).

        Returns:
            ExperimentReportRaw. Missing login, a non-200, a type mismatch,
            a damaged payload, or a missing result/metadata section raises
            PlayStoreClientError instead of an empty report.
        """
        experiment_id = self._require_experiment_id(experiment_id)
        developer_id = self._require_console_numeric_id(developer_id, "developer-id")
        app_id = self._require_console_numeric_id(app_id, "app-id")
        body = {
            "6": {
                "1": {"1": developer_id},
                "2": {"1": app_id},
                "3": {"1": experiment_id},
            }
        }
        response = self._play_console_startup_rpc(
            self._EXPERIMENT_REPORT_RPC,
            developer_id,
            app_id,
            body=body,
            failure_noun="空报告",
        )
        return self.parse_experiment_report_startup(response, experiment_id)
