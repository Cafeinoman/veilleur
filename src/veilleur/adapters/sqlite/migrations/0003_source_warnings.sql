-- SPDX-License-Identifier: EUPL-1.2
-- Warnings of each collection (spec DV-05, ADR-0027): a JSON array of stable codes, empty for older rows.

ALTER TABLE source_status ADD COLUMN warnings TEXT NOT NULL DEFAULT '[]';
