-- The size of a video's poster frame, the small JPEG kept beside its file, so that the disk use of a result
-- (`size_bytes + poster_bytes`) is known from its row: the pin limit counts both. 0 for an image, and for a
-- video whose poster is not made (yet). Written when the poster is saved; corrected at startup from the file
-- on disk.
ALTER TABLE result ADD COLUMN poster_bytes bigint NOT NULL DEFAULT 0 CHECK (poster_bytes >= 0);
