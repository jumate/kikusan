"""Job queue manager for async downloads with real-time progress tracking."""

import asyncio
import logging
import shutil
import uuid
from asyncio import Queue, Task
from datetime import datetime
from pathlib import Path
from typing import Optional

from kikusan.config import get_config
from kikusan.download import download
from kikusan.metadata_enrichment import apply_download_metadata
from kikusan.models.queue import DownloadJob, JobStatus
from kikusan.playlist import add_to_m3u

logger = logging.getLogger(__name__)


class QueueManager:
    """Manages download job queue with async worker."""

    def __init__(self, max_history: int = 100):
        """Initialize queue manager.

        Args:
            max_history: Maximum number of completed/failed jobs to keep in history
        """
        self.queue: Queue[DownloadJob] = Queue()
        self.jobs: dict[str, DownloadJob] = {}
        self.worker_task: Optional[Task] = None
        self._running = False
        self._jobs_lock = asyncio.Lock()  # Protect concurrent access to self.jobs
        self._cancelled_job_ids: set[str] = set()
        self.max_history = max_history

    async def start(self):
        """Start the background worker."""
        if self._running:
            return
        self._running = True
        self.worker_task = asyncio.create_task(self._worker())
        logger.info("Queue manager started")

    async def stop(self):
        """Stop the background worker gracefully."""
        self._running = False
        if self.worker_task:
            self.worker_task.cancel()
            try:
                await self.worker_task
            except asyncio.CancelledError:
                pass
        async with self._jobs_lock:
            self._cancelled_job_ids.clear()
        logger.info("Queue manager stopped")

    async def add_job(
        self,
        video_id: str,
        title: str,
        artist: str,
        format: str = "opus",
        artists: Optional[list[str]] = None,
        playlist_name: Optional[str] = None,
        is_pure_album: bool = False,
        move_to_root: bool = False,
        album_artist: Optional[str] = None,
        nested_folders: bool = True,
        custom_album_name: Optional[str] = None,
        is_compilation: bool = False,
        original_album: Optional[str] = None,
        cover_url: Optional[str] = None,
    ) -> str:
        """
        Add a download job to the queue.

        Args:
            video_id: YouTube video ID
            title: Track title
            artist: Track artist
            format: Audio format (opus, mp3, flac)
            artists: List of individual artist names for multi-value tags
            playlist_name: Resolved playlist name for this job (from Remote-User header)
            is_pure_album: Download as part of an album (groups in recent_download)
            move_to_root: If True, move files from recent_download to the root music folder
            album_artist: The main artist for the whole album
            nested_folders: If True, create Artist/Album structure
            custom_album_name: Custom name for the album folder/tag
            is_compilation: Whether this album is a compilation
            original_album: Original album name to save in tags

        Returns:
            Job ID
        """
        job_id = str(uuid.uuid4())
        job = DownloadJob(
            id=job_id,
            video_id=video_id,
            title=title,
            artist=artist,
            format=format,
            status=JobStatus.QUEUED,
            artists=artists,
            playlist_name=playlist_name,
            is_pure_album=is_pure_album,
            move_to_root=move_to_root,
            album_artist=album_artist,
            nested_folders=nested_folders,
            custom_album_name=custom_album_name,
            is_compilation=is_compilation,
            original_album=original_album,
            cover_url=cover_url,
        )
        async with self._jobs_lock:
            self.jobs[job_id] = job
        await self.queue.put(job)
        logger.info("Added job to queue: %s - %s (id=%s)", artist, title, job_id)
        return job_id

    async def _worker(self):
        """Background worker that processes jobs from the queue."""
        logger.info("Worker started")
        while self._running:
            try:
                # Get job from queue with timeout
                try:
                    job = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue

                # Skip jobs that were removed before the worker picked them up.
                async with self._jobs_lock:
                    should_skip = (
                        job.id in self._cancelled_job_ids
                        or job.id not in self.jobs
                        or self.jobs[job.id].status != JobStatus.QUEUED
                    )
                    if should_skip:
                        self._cancelled_job_ids.discard(job.id)

                if should_skip:
                    logger.info("Skipping removed/cancelled job (id=%s)", job.id)
                    continue

                # Process the job
                await self._process_job(job)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception("Worker error: %s", e)

        logger.info("Worker stopped")

    async def _process_job(self, job: DownloadJob):
        """
        Process a single download job.

        Args:
            job: The job to process
        """
        logger.info("Processing job: %s - %s (id=%s)", job.artist, job.title, job.id)
        async with self._jobs_lock:
            existing_job = self.jobs.get(job.id)
            if existing_job is None:
                logger.info("Job no longer exists before processing (id=%s)", job.id)
                return
            existing_job.status = JobStatus.DOWNLOADING
        config = get_config()

        def progress_callback(progress_data: dict):
            """Update job progress from yt-dlp hook."""
            job.progress = progress_data.get("percent", 0.0)
            job.speed = progress_data.get("speed", "")
            job.eta = progress_data.get("eta", "")

        try:
            # Determinar el modo de organización
            target_mode = "pure_album" if job.is_pure_album else config.organization_mode
            
            
            # NUEVO: Descargar portada si es una playlist y no existe ya
            if job.is_pure_album and job.cover_url:
                try:
                    from kikusan.download import _get_pure_album_dir
                    import urllib.request
                    
                    # Calculamos la ruta donde irá el álbum
                    info = {"album": job.custom_album_name, "artist": job.album_artist}
                    target_dir = _get_pure_album_dir(
                        config.download_dir, info, job.album_artist, 
                        job.nested_folders, job.custom_album_name
                    )
                    target_dir.mkdir(parents=True, exist_ok=True)
                    cover_path = target_dir / "folder.jpg"
                    
                    # Si no existe la portada, la descargamos
                    if not cover_path.exists():
                        logger.info("Downloading cover art to %s", cover_path)
                        urllib.request.urlretrieve(job.cover_url, cover_path)
                except Exception as e:
                    logger.warning("Failed to download cover art: %s", e)

            # Run download in thread pool to avoid blocking
            loop = asyncio.get_event_loop()
            audio_path = await loop.run_in_executor(
                None,
                lambda: download(
                    video_id=job.video_id,
                    output_dir=config.download_dir,
                    audio_format=job.format,
                    filename_template=config.filename_template,
                    fetch_lyrics=True,
                    progress_callback=progress_callback,
                    organization_mode=target_mode,
                    use_primary_artist=config.use_primary_artist,
                    cookie_file=config.cookie_file_path,
                    artists=job.artists,
                    apply_replaygain=config.replaygain,
                    album_artist=job.album_artist,
                    nested_folders=job.nested_folders,
                    custom_album_name=job.custom_album_name,
                    is_compilation=job.is_compilation,
                    original_album=job.original_album,
                ),
            )

            if audio_path:
                apply_download_metadata(audio_path, job.title, job.artist)

            # Si es pure_album y el usuario marcó mover a la raíz, lo movemos
            if audio_path and job.is_pure_album and job.move_to_root:
                try:
                    recent_dir = Path(config.download_dir) / "recent_download"
                    if recent_dir in audio_path.parents:
                        source_folder = audio_path.parent                         
                        rel_path = audio_path.relative_to(recent_dir)
                        new_path = Path(config.download_dir) / rel_path
                        new_path.parent.mkdir(parents=True, exist_ok=True)

                        # 1. Movemos el audio
                        shutil.move(str(audio_path), str(new_path))
                        
                        # 2. Movemos el archivo .lrc si existe
                        old_lrc = audio_path.with_suffix('.lrc')
                        new_lrc = new_path.with_suffix('.lrc')
                        if old_lrc.exists():
                            shutil.move(str(old_lrc), str(new_lrc))

                        # 3. Movemos la portada folder.jpg si existe
                        old_cover = source_folder / "folder.jpg"
                        new_cover = new_path.parent / "folder.jpg"
                        if old_cover.exists() and not new_cover.exists():
                            shutil.move(str(old_cover), str(new_cover))

                        # 4. Borrar archivos temporales (.webp, .jpg) huérfanos de la carpeta origen
                        for temp_img in source_folder.glob("*.webp"):
                            try:
                                temp_img.unlink()
                                logger.info("Deleted orphan temp image: %s", temp_img.name)
                            except OSError:
                                pass
                        
                        # Intentar borrar la carpeta de origen si se ha quedado vacía
                        try:
                            source_folder.rmdir()
                            logger.info("Carpeta temporal eliminada: %s", source_folder)
                            
                            # Si es estructura anidada, intentar borrar la carpeta del artista
                            if job.nested_folders and source_folder.parent != recent_dir:
                                source_folder.parent.rmdir()
                                logger.info("Carpeta temporal de artista eliminada: %s", source_folder.parent)
                        except OSError:
                            pass                            

                        audio_path = new_path
                        logger.info("Álbum movido a la raíz: %s", audio_path.parent)
                except Exception as move_err:
                    logger.error("Error moviendo archivos de recent_download a la raíz: %s", move_err)

            # Add to playlist if configured
            playlist_name = job.playlist_name or config.web_playlist_name
            if audio_path and playlist_name:
                await loop.run_in_executor(
                    None, lambda: add_to_m3u([audio_path], playlist_name, config.download_dir)
                )

            async with self._jobs_lock:
                current_job = self.jobs.get(job.id)
                if current_job is None:
                    logger.info("Job removed while finishing (id=%s)", job.id)
                    return
                current_job.status = JobStatus.COMPLETED
                current_job.file_path = str(audio_path) if audio_path else None
                current_job.completed_at = datetime.now()
                current_job.progress = 100.0
            logger.info("Job completed: %s - %s (id=%s)", job.artist, job.title, job.id)

        except Exception as e:
            logger.exception("Job failed: %s - %s (id=%s): %s", job.artist, job.title, job.id, e)
            async with self._jobs_lock:
                current_job = self.jobs.get(job.id)
                if current_job is None:
                    logger.info("Job removed while failing (id=%s)", job.id)
                    return
                current_job.status = JobStatus.FAILED
                current_job.error = str(e)
                current_job.completed_at = datetime.now()

        # Cleanup old jobs to prevent memory leak
        await self.cleanup_old_jobs()

    async def get_job(self, job_id: str) -> Optional[DownloadJob]:
        """
        Get a job by ID.

        Args:
            job_id: The job ID

        Returns:
            The job or None if not found
        """
        async with self._jobs_lock:
            return self.jobs.get(job_id)

    async def list_jobs(self) -> list[DownloadJob]:
        """
        List all jobs ordered by creation time (newest first).

        Returns:
            List of jobs
        """
        async with self._jobs_lock:
            return sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)

    async def remove_job(self, job_id: str) -> bool:
        """
        Remove a job from the queue or clear if completed/failed.

        Args:
            job_id: The job ID to remove

        Returns:
            True if removed, False if not found
        """
        async with self._jobs_lock:
            job = self.jobs.get(job_id)
            if not job:
                return False

            # Can only remove queued jobs or clear completed/failed
            if job.status in (JobStatus.COMPLETED, JobStatus.FAILED):
                del self.jobs[job_id]
                self._cancelled_job_ids.discard(job_id)
                logger.info("Cleared job: %s (id=%s)", job.status.value, job_id)
                return True
            elif job.status == JobStatus.QUEUED:
                # Remove job immediately and mark its id so worker skips stale queue entry.
                del self.jobs[job_id]
                self._cancelled_job_ids.add(job_id)
                logger.info("Cancelled and removed queued job (id=%s)", job_id)
                return True

            return False

    async def cleanup_old_jobs(self):
        """Remove old completed/failed jobs beyond max_history limit.

        Keeps the most recent completed/failed jobs up to max_history.
        Active (queued/downloading) jobs are never removed.
        """
        async with self._jobs_lock:
            # Separate completed/failed jobs from active jobs
            completed_failed = [
                job for job in self.jobs.values()
                if job.status in (JobStatus.COMPLETED, JobStatus.FAILED)
            ]

            # If we're over the limit, remove oldest jobs
            if len(completed_failed) > self.max_history:
                # Sort by completion time (oldest first)
                completed_failed.sort(
                    key=lambda j: j.completed_at or j.created_at
                )

                # Remove oldest jobs beyond the limit
                num_to_remove = len(completed_failed) - self.max_history
                for job in completed_failed[:num_to_remove]:
                    del self.jobs[job.id]
                    logger.debug(
                        "Cleaned up old job: %s (id=%s, completed=%s)",
                        job.status.value,
                        job.id,
                        job.completed_at
                    )

                logger.info(
                    "Cleaned up %d old jobs (keeping %d most recent)",
                    num_to_remove,
                    self.max_history
                )

    async def get_stats(self) -> dict:
        """
        Get queue statistics.

        Returns:
            Dict with queue stats
        """
        async with self._jobs_lock:
            queued = sum(1 for j in self.jobs.values() if j.status == JobStatus.QUEUED)
            downloading = sum(1 for j in self.jobs.values() if j.status == JobStatus.DOWNLOADING)
            completed = sum(1 for j in self.jobs.values() if j.status == JobStatus.COMPLETED)
            failed = sum(1 for j in self.jobs.values() if j.status == JobStatus.FAILED)

            return {
                "total": len(self.jobs),
                "queued": queued,
                "downloading": downloading,
                "completed": completed,
                "failed": failed,
            }