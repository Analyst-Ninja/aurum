{#
    REFERENCE MODEL for the bronze layer. The other six br_* models follow this
    shape exactly, changing only the source name and the column list.

    Bronze does three things and nothing else:
      1. deduplicate  - landing appends on every run, so rows repeat
      2. type         - landing columns are text/double, whatever pandas wrote
      3. rename       - uppercase quoted identifiers become snake_case

    Bronze does NOT clean. No filtering bad ticks, no adjusting prices, no
    parsing period labels. Those belong in silver staging, where they can be
    tested and reasoned about separately from the mirror.
#}

{{
    config(
        materialized='incremental',
        table_type='iceberg',
        unique_key='md5_hash',
        incremental_strategy='merge',
        partitioned_by=['month(datetime)']
    )
}}

with

source as (

    select * from {{ source('landing', 'ohlcv_1min') }}

    {% if is_incremental() %}
    {#
        Re-read a window of history rather than only new rows. RUN_DATE is
        stored as text, so it is cast before comparison. delete+insert then
        replaces that whole window, which keeps the model idempotent when a
        backfill re-lands old run dates.
    #}
    where cast(run_date as date) >= (
        select date_add('day', -{{ var("window_lookback_days") }}, coalesce(max(run_date), date '1900-01-01'))
        from {{ this }}
    )
    {% endif %}

),

deduplicated as (

    {#
        Landing appends, so one MD5_HASH can appear many times. Observed in
        this table: 1503 rows are repeats, and within a repeat group the
        earlier row can carry a NULL close that a later run filled in. Keep
        the newest write.

        EXECUTION_ID is a YYYYMMDD_HHMMSSssssss stamp, so a plain descending
        string sort is chronological.
    #}
    select
        *,
        row_number() over (
            partition by md5_hash
            order by execution_id desc, run_date desc
        ) as _row_num

    from source

),

renamed as (

    select
        -- Natural key
        symbol                          as symbol,
        cast(date as timestamp)         as datetime,

        -- Prices. Cast to double to avoid Trino bare decimal(38,0) truncation
        -- and decimal overflow in downstream ratio chains.
        cast(open as double)            as open,
        cast(high as double)            as high,
        cast(low as double)             as low,
        cast(close as double)           as close,

        cast(adj_close as double)       as adj_close,
        cast(stock_splits as double)    as stock_splits,
        cast(dividends as double)       as dividends,

        -- Volume arrives as double precision despite being a share count.
        cast(volume as bigint)          as volume,

        -- Ingestion metadata, carried through for lineage and watermarking.
        cast(run_date as date)          as run_date,
        execution_id                    as execution_id,
        md5_hash                        as md5_hash

    from deduplicated
    where _row_num = 1

)

select * from renamed
