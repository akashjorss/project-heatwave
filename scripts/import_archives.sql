CREATE TABLE IF NOT EXISTS project_heatwave.edf_remit_archive_full
ENGINE = MergeTree ORDER BY tuple()
AS SELECT *
FROM url(
    'https://opendata.edf.fr/data-fair/api/v1/datasets/historique-des-indisponibilites-des-moyens-de-production-de-edf-sa-depuis-2015/full',
    'CSVWithNames'
);

CREATE TABLE IF NOT EXISTS project_heatwave.rte_national_archive_full
ENGINE = MergeTree ORDER BY tuple()
AS SELECT *
FROM url(
    'https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-cons-def/exports/csv',
    'CSVWithNames'
)
SETTINGS format_csv_delimiter = ';', input_format_csv_use_best_effort_in_schema_inference = 0;

CREATE TABLE IF NOT EXISTS project_heatwave.rte_regional_archive_full
ENGINE = MergeTree ORDER BY tuple()
AS SELECT *
FROM url(
    'https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-regional-cons-def/exports/csv',
    'CSVWithNames'
)
SETTINGS format_csv_delimiter = ';', input_format_csv_use_best_effort_in_schema_inference = 0;
