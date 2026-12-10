-- Persistent prompt overrides: admin-set custom system instructions for pipeline
-- steps (intent, rewrite, answer, rerank). Loaded at startup into the in-memory
-- cache (app/logic/prompt_registry.py) so overrides survive pod restarts.
-- Written through on PUT /prompts/{key}; deleted on POST /prompts/{key}/reset.

IF OBJECT_ID('dbo.prompt_overrides', 'U') IS NULL
BEGIN
  CREATE TABLE dbo.prompt_overrides (
    [key]      NVARCHAR(50)   NOT NULL PRIMARY KEY,
    template   NVARCHAR(MAX)  NOT NULL,
    version    INT            NOT NULL DEFAULT 1,
    updated_at DATETIME2      NOT NULL DEFAULT SYSUTCDATETIME()
  );
END
GO

DROP PROCEDURE IF EXISTS dbo.upsert_prompt_override;
GO
DROP PROCEDURE IF EXISTS dbo.delete_prompt_override;
GO
DROP PROCEDURE IF EXISTS dbo.list_prompt_overrides;
GO

-- [@p_key, @p_template, @p_version] — called by set_override in prompt_registry.py
CREATE PROCEDURE dbo.upsert_prompt_override(
  @p_key      NVARCHAR(50),
  @p_template NVARCHAR(MAX),
  @p_version  INT = 1
)
AS
BEGIN
  SET NOCOUNT ON;
  IF EXISTS (SELECT 1 FROM dbo.prompt_overrides WHERE [key] = @p_key)
    UPDATE dbo.prompt_overrides
    SET template = @p_template, version = @p_version, updated_at = SYSUTCDATETIME()
    WHERE [key] = @p_key;
  ELSE
    INSERT INTO dbo.prompt_overrides ([key], template, version, updated_at)
    VALUES (@p_key, @p_template, @p_version, SYSUTCDATETIME());
END
GO

-- [@p_key] — called by clear_override in prompt_registry.py
CREATE PROCEDURE dbo.delete_prompt_override(
  @p_key NVARCHAR(50)
)
AS
BEGIN
  SET NOCOUNT ON;
  DELETE FROM dbo.prompt_overrides WHERE [key] = @p_key;
END
GO

-- [] — called by load_overrides_from_db at startup
CREATE PROCEDURE dbo.list_prompt_overrides
AS
BEGIN
  SET NOCOUNT ON;
  SELECT [key], template, version, updated_at
  FROM dbo.prompt_overrides
  ORDER BY [key];
END
GO
