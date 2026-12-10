-- Add document_language to dbo.files and update the stored procedures that read/write it.
-- Safe to re-run: all DDL changes are guarded with existence checks.
--
-- document_language records which language collection a file's chunks were indexed into:
--   'en'    -> chatbot_policies          (English documents, the original default)
--   'ar'    -> chatbot_policies_ar       (Arabic documents)
--   'mixed' -> chatbot_policies_mixed    (bilingual/mixed-language documents)
-- Existing rows default to 'en', keeping them mapped to the original collection.

-- ============================================================
-- 1. Add column (idempotent)
-- ============================================================

IF COL_LENGTH('dbo.files', 'document_language') IS NULL
  ALTER TABLE dbo.files ADD document_language NVARCHAR(10) NOT NULL DEFAULT 'en';
GO

-- Back-fill any rows written before this migration (should be none, but safe).
UPDATE dbo.files SET document_language = 'en' WHERE document_language IS NULL OR document_language = '';
GO

-- ============================================================
-- 2. Recreate upsert_file to accept and store document_language
-- ============================================================

DROP PROCEDURE IF EXISTS dbo.upsert_file;
GO

-- @p_document_language defaults to NULL: INSERT treats NULL as 'en';
-- UPDATE treats NULL as "keep the existing value" so a caller that does not
-- know the language (e.g. the processing-status writer) cannot overwrite it.
CREATE PROCEDURE dbo.upsert_file(
  @p_id                   INT,
  @p_name                 NVARCHAR(255),
  @p_mimetype             NVARCHAR(100),
  @p_file_path            NVARCHAR(1000),
  @p_extracted_text_path  NVARCHAR(1000),
  @p_is_active            BIT,
  @p_vector_store_file_id NVARCHAR(255),
  @p_updated_by           NVARCHAR(255),
  @p_document_language    NVARCHAR(10) = NULL
)
AS
BEGIN
  SET NOCOUNT ON;
  IF @p_id IS NULL
  BEGIN
    INSERT INTO dbo.files
      (name, mimetype, file_path, extracted_text_path, is_active,
       vector_store_file_id, created_by, created_on, document_language)
    VALUES
      (@p_name, @p_mimetype, @p_file_path, @p_extracted_text_path,
       COALESCE(@p_is_active, 1), @p_vector_store_file_id, @p_updated_by,
       SYSUTCDATETIME(), COALESCE(@p_document_language, 'en'));
    SELECT CAST(SCOPE_IDENTITY() AS INT) AS id;
  END
  ELSE
  BEGIN
    UPDATE dbo.files
    SET name                 = @p_name,
        mimetype             = @p_mimetype,
        file_path            = @p_file_path,
        extracted_text_path  = @p_extracted_text_path,
        is_active            = @p_is_active,
        vector_store_file_id = @p_vector_store_file_id,
        updated_by           = @p_updated_by,
        updated_on           = SYSUTCDATETIME(),
        document_language    = COALESCE(@p_document_language, document_language)
    WHERE id = @p_id;
    SELECT @p_id AS id;
  END
END
GO

-- ============================================================
-- 3. Recreate filter_files to include document_language
-- ============================================================

DROP PROCEDURE IF EXISTS dbo.filter_files;
GO

CREATE PROCEDURE dbo.filter_files(
  @p_id        INT,
  @p_name      NVARCHAR(255),
  @p_mimetype  NVARCHAR(100),
  @p_is_active BIT,
  @p_page_number INT,
  @p_page_size   INT
)
AS
BEGIN
  SET NOCOUNT ON;
  DECLARE @v_limit  INT = COALESCE(@p_page_size, 10);
  DECLARE @v_offset INT = (COALESCE(@p_page_number, 1) - 1) * @v_limit;

  SELECT id, name, mimetype, file_path, extracted_text_path, vector_store_file_id,
         processing_status, processing_error, is_active,
         document_key, version_number, is_latest, version_label, effective_date,
         document_language,
         created_by, created_on, updated_by, updated_on
  FROM dbo.files
  WHERE (@p_id       IS NULL OR id       = @p_id)
    AND (@p_name     IS NULL OR name     LIKE '%' + @p_name + '%')
    AND (@p_mimetype IS NULL OR mimetype = @p_mimetype)
    AND (@p_is_active IS NULL OR is_active = @p_is_active)
  ORDER BY created_on DESC
  OFFSET @v_offset ROWS FETCH NEXT @v_limit ROWS ONLY;
END
GO
