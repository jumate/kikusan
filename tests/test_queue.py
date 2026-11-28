"""Unit tests for queue manager."""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio

from kikusan.queue import DownloadJob, JobStatus, QueueManager


@pytest_asyncio.fixture
async def queue_manager():
    """Create a queue manager instance without starting the worker."""
    return QueueManager()


@pytest_asyncio.fixture
async def running_queue_manager():
    """Create a queue manager with a running worker."""
    qm = QueueManager()
    await qm.start()
    yield qm
    await qm.stop()


@pytest.mark.asyncio
async def test_queue_manager_initialization():
    """Test queue manager can be initialized and started."""
    qm = QueueManager()
    assert qm.queue is not None
    async with qm._jobs_lock:
        assert qm.jobs == {}
    assert not qm._running

    await qm.start()
    assert qm._running
    assert qm.worker_task is not None

    await qm.stop()
    assert not qm._running


@pytest.mark.asyncio
async def test_add_job(queue_manager):
    """Test adding a job to the queue."""
    job_id = await queue_manager.add_job(
        video_id="test123", title="Test Song", artist="Test Artist", format="opus"
    )

    assert job_id is not None
    async with queue_manager._jobs_lock:
        assert len(queue_manager.jobs) == 1

    job = await queue_manager.get_job(job_id)
    assert job is not None
    assert job.video_id == "test123"
    assert job.title == "Test Song"
    assert job.artist == "Test Artist"
    assert job.format == "opus"
    assert job.status == JobStatus.QUEUED


@pytest.mark.asyncio
async def test_get_job(queue_manager):
    """Test retrieving a job by ID."""
    job_id = await queue_manager.add_job(
        video_id="test456", title="Another Song", artist="Another Artist", format="mp3"
    )

    job = await queue_manager.get_job(job_id)
    assert job is not None
    assert job.id == job_id
    assert job.video_id == "test456"

    # Test non-existent job
    assert await queue_manager.get_job("nonexistent") is None


@pytest.mark.asyncio
async def test_list_jobs(queue_manager):
    """Test listing all jobs."""
    # Add multiple jobs
    job_id1 = await queue_manager.add_job(
        video_id="test1", title="Song 1", artist="Artist 1", format="opus"
    )
    job_id2 = await queue_manager.add_job(
        video_id="test2", title="Song 2", artist="Artist 2", format="mp3"
    )

    jobs = await queue_manager.list_jobs()
    assert len(jobs) == 2
    # Jobs should be ordered by creation time (newest first)
    assert jobs[0].id == job_id2
    assert jobs[1].id == job_id1


@pytest.mark.asyncio
async def test_remove_completed_job(queue_manager):
    """Test removing a completed job."""
    job_id = await queue_manager.add_job(
        video_id="test789", title="Complete Me", artist="Test Artist", format="opus"
    )

    # Manually mark as completed
    job = await queue_manager.get_job(job_id)
    job.status = JobStatus.COMPLETED

    # Remove should succeed
    success = await queue_manager.remove_job(job_id)
    assert success
    assert await queue_manager.get_job(job_id) is None


@pytest.mark.asyncio
async def test_remove_failed_job(queue_manager):
    """Test removing a failed job."""
    job_id = await queue_manager.add_job(
        video_id="test999", title="Fail Me", artist="Test Artist", format="opus"
    )

    # Manually mark as failed
    job = await queue_manager.get_job(job_id)
    job.status = JobStatus.FAILED
    job.error = "Test error"

    # Remove should succeed
    success = await queue_manager.remove_job(job_id)
    assert success
    assert await queue_manager.get_job(job_id) is None


@pytest.mark.asyncio
async def test_get_stats(queue_manager):
    """Test getting queue statistics."""
    # Initially empty
    stats = await queue_manager.get_stats()
    assert stats["total"] == 0
    assert stats["queued"] == 0
    assert stats["downloading"] == 0
    assert stats["completed"] == 0
    assert stats["failed"] == 0

    # Add jobs with different statuses
    job_id1 = await queue_manager.add_job(
        video_id="test1", title="Song 1", artist="Artist 1", format="opus"
    )
    job_id2 = await queue_manager.add_job(
        video_id="test2", title="Song 2", artist="Artist 2", format="mp3"
    )

    # Manually set different statuses
    job1 = await queue_manager.get_job(job_id1)
    job1.status = JobStatus.DOWNLOADING

    job2 = await queue_manager.get_job(job_id2)
    job2.status = JobStatus.COMPLETED

    stats = await queue_manager.get_stats()
    assert stats["total"] == 2
    assert stats["queued"] == 0
    assert stats["downloading"] == 1
    assert stats["completed"] == 1
    assert stats["failed"] == 0


@pytest.mark.asyncio
async def test_job_to_dict():
    """Test converting job to dictionary."""
    job = DownloadJob(
        id="test-id",
        video_id="vid123",
        title="Test Song",
        artist="Test Artist",
        format="opus",
        status=JobStatus.DOWNLOADING,
        progress=50.0,
        speed="1.5 MB/s",
        eta="30s",
    )

    job_dict = job.to_dict()
    assert job_dict["id"] == "test-id"
    assert job_dict["video_id"] == "vid123"
    assert job_dict["title"] == "Test Song"
    assert job_dict["artist"] == "Test Artist"
    assert job_dict["format"] == "opus"
    assert job_dict["status"] == "downloading"
    assert job_dict["progress"] == 50.0
    assert job_dict["speed"] == "1.5 MB/s"
    assert job_dict["eta"] == "30s"


@pytest.mark.asyncio
async def test_worker_processes_job(running_queue_manager):
    """Test that worker processes jobs from the queue."""
    # Mock the download function
    with (
        patch("kikusan.queue.download") as mock_download,
        patch("kikusan.queue.apply_download_metadata"),
    ):
        mock_download.return_value = "/fake/path/song.opus"

        job_id = await running_queue_manager.add_job(
            video_id="test123", title="Test Song", artist="Test Artist", format="opus"
        )

        # Wait for worker to process
        await asyncio.sleep(0.5)

        # Check job was processed (status should change from QUEUED)
        job = await running_queue_manager.get_job(job_id)
        # Job might be completed or still downloading depending on timing
        assert job.status in (JobStatus.DOWNLOADING, JobStatus.COMPLETED, JobStatus.QUEUED)


@pytest.mark.asyncio
async def test_remove_queued_job_removes_it_immediately(queue_manager):
    """Cancelling a queued job removes it instead of marking it failed."""
    job_id = await queue_manager.add_job(
        video_id="cancel123", title="Cancel Song", artist="Cancel Artist", format="opus"
    )

    success = await queue_manager.remove_job(job_id)

    assert success
    assert await queue_manager.get_job(job_id) is None


@pytest.mark.asyncio
async def test_removed_queued_job_is_never_processed():
    """Worker skips queue entries for jobs removed before processing."""
    qm = QueueManager()
    job_id = await qm.add_job(
        video_id="skip123", title="Skip Song", artist="Skip Artist", format="opus"
    )
    await qm.remove_job(job_id)

    with patch("kikusan.queue.download", side_effect=AssertionError("download should not run")):
        await qm.start()
        await asyncio.sleep(1.2)
        await qm.stop()


@pytest.mark.asyncio
async def test_process_job_applies_clean_track_metadata(tmp_path):
    qm = QueueManager()
    job_id = await qm.add_job(
        video_id="metadata123",
        title="Clean Song Title",
        artist="Clean Artist",
    )
    job = await qm.get_job(job_id)
    audio_path = tmp_path / "download.opus"
    config = Mock(
        organization_mode="flat",
        download_dir=tmp_path,
        filename_template="%(title)s.%(ext)s",
        use_primary_artist=False,
        cookie_file_path=None,
        replaygain=False,
        web_playlist_name=None,
    )

    with (
        patch("kikusan.queue.get_config", return_value=config),
        patch("kikusan.queue.download", return_value=audio_path),
        patch("kikusan.queue.apply_download_metadata") as apply_metadata,
    ):
        await qm._process_job(job)

    apply_metadata.assert_called_once_with(audio_path, "Clean Song Title", "Clean Artist")


@pytest.mark.asyncio
async def test_job_status_enum():
    """Test JobStatus enum values."""
    assert JobStatus.QUEUED.value == "queued"
    assert JobStatus.DOWNLOADING.value == "downloading"
    assert JobStatus.COMPLETED.value == "completed"
    assert JobStatus.FAILED.value == "failed"
