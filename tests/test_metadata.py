from memories.indexer.metadata import (
    date_from_filename,
    extract_fields,
    looks_like_screenshot,
    media_kind,
    pick_date,
)


def test_exif_date_with_offset():
    p = pick_date({"EXIF:DateTimeOriginal": "2024:03:15 14:02:11", "EXIF:OffsetTimeOriginal": "+02:00"}, "a.jpg", 0, "photo")
    assert (p.taken_local, p.tz_offset, p.source) == ("2024-03-15T14:02:11", "+02:00", "exif")


def test_exif_wins_over_filename_and_mtime():
    p = pick_date({"EXIF:DateTimeOriginal": "2020:01:02 03:04:05"}, "IMG_20240315_140211.jpg", 1_700_000_000, "photo")
    assert p.source == "exif" and p.taken_local == "2020-01-02T03:04:05"


def test_zero_exif_date_is_ignored():
    p = pick_date({"EXIF:DateTimeOriginal": "0000:00:00 00:00:00"}, "IMG_20240315_140211.jpg", 0, "photo")
    assert p.source == "filename"


def test_video_creation_date_keeps_local_time():
    p = pick_date({"QuickTime:CreationDate": "2023:07:01 18:30:00+02:00"}, "v.mov", 0, "video")
    assert (p.taken_local, p.tz_offset, p.source) == ("2023-07-01T18:30:00", "+02:00", "video")


def test_video_utc_create_date_converted_to_home_zone():
    p = pick_date({"QuickTime:CreateDate": "2023:07:01 16:30:00"}, "v.mp4", 0, "video", "Africa/Maputo")
    assert (p.taken_local, p.tz_offset) == ("2023-07-01T18:30:00", "+02:00")


def test_filename_patterns():
    assert date_from_filename("IMG_20240315_140211.jpg").isoformat() == "2024-03-15T14:02:11"
    assert date_from_filename("PXL_20240315_140211123.jpg").isoformat() == "2024-03-15T14:02:11"
    assert date_from_filename("Screenshot_20240315-140211.png").isoformat() == "2024-03-15T14:02:11"
    assert date_from_filename("IMG-20240315-WA0001.jpg").date().isoformat() == "2024-03-15"
    assert date_from_filename("Photo 2024-03-15 at 14.02.11.jpeg").isoformat() == "2024-03-15T14:02:11"
    assert date_from_filename("holiday.jpg") is None
    assert date_from_filename("IMG_20241399_000000.jpg") is None


def test_mtime_fallback_uses_home_zone():
    p = pick_date({}, "/x/holiday.jpg", 1_710_511_331, "photo", "Africa/Maputo")  # 2024-03-15 14:02:11 UTC
    assert (p.taken_local, p.source) == ("2024-03-15T16:02:11", "mtime")


def test_extract_fields():
    f = extract_fields({"Composite:GPSLatitude": -25.9692, "Composite:GPSLongitude": 32.5732,
                        "EXIF:Make": "Google", "EXIF:Model": "Pixel 7", "File:ImageWidth": 4000})
    assert (f.lat, f.lon, f.camera, f.width) == (-25.9692, 32.5732, "Google Pixel 7", 4000)
    v = extract_fields({"QuickTime:GPSCoordinates": "-23.865 35.383 10", "QuickTime:Duration": 12.5})
    assert (v.lat, v.lon, v.duration) == (-23.865, 35.383, 12.5)
    assert extract_fields({"Composite:GPSLatitude": 0, "Composite:GPSLongitude": 0}).lat is None


def test_screenshots_and_kinds():
    assert looks_like_screenshot("/Pictures/Screenshot_2024.png", None, 1080, 2400)
    assert looks_like_screenshot("/x/a.png", None, 1080, 2400)
    assert not looks_like_screenshot("/x/a.jpg", "Pixel 7", 1080, 2400)
    assert not looks_like_screenshot("/x/a.jpg", None, 4000, 3000)
    assert media_kind("a.HEIC") == "photo" and media_kind("b.mov") == "video" and media_kind("c.pdf") is None
