-- Replace the existing RPC in place so callers and grants carry forward.
-- The candidate queries use the existing HNSW and full-text GIN indexes.
create or replace function public.match_document_chunks (
  query_embedding extensions.vector(768),
  query_text text default '',
  match_count integer default 5,
  filter jsonb default '{}'::jsonb,
  vector_candidate_count integer default 50,
  text_candidate_count integer default 50
)
returns table (
  id uuid,
  document_id uuid,
  source text,
  chunk_index integer,
  chunk_type text,
  section_heading text,
  page_start integer,
  page_end integer,
  content text,
  metadata jsonb,
  similarity float
)
language plpgsql
set hnsw.ef_search = '400'
set plan_cache_mode = 'force_custom_plan'
as $$
declare
  vector_limit integer := greatest(match_count, vector_candidate_count);
  text_limit integer := greatest(match_count, text_candidate_count);
  text_query tsquery := websearch_to_tsquery('english', nullif(trim(query_text), ''));
begin
  return query
  with search_input as (
    select
      nullif(trim(query_text), '') as raw_query,
      lower(coalesce(query_text, '')) as lower_query
  ),
  vector_candidates as materialized (
    select dc.id, dc.embedding <=> query_embedding as distance
    from public.document_chunks dc
    where dc.metadata @> filter
      and exists (
        select 1
        from public.documents d
        where d.id = dc.document_id and d.metadata->>'ingest_status' = 'indexed'
        -- Keep the eligibility check from turning the ordered index scan into a join.
        offset 0
      )
    order by dc.embedding <=> query_embedding
    limit vector_limit
  ),
  vector_shortfall as (
    select count(*) < vector_limit as use_exact
    from vector_candidates
  ),
  exact_vector_candidates as (
    select dc.id, dc.embedding <=> query_embedding as distance
    from public.document_chunks dc
    join public.documents d on d.id = dc.document_id
    where d.metadata->>'ingest_status' = 'indexed' and dc.metadata @> filter
    -- The expression forces exact distance ordering if HNSW returns too few rows.
    order by (dc.embedding <=> query_embedding) + 0
    limit (select case when use_exact then vector_limit else 0 end from vector_shortfall)
  ),
  vector_matches as (
    select
      chosen.id,
      row_number() over (order by chosen.distance) as vector_rank,
      greatest(0, 1 - chosen.distance) as vector_similarity
    from (
      select vc.id, vc.distance
      from vector_candidates vc
      where not (select use_exact from vector_shortfall)
      union all
      select evc.id, evc.distance from exact_vector_candidates evc
    ) chosen
  ),
  text_candidates as (
    select
      dc.id,
      ts_rank_cd(
        to_tsvector('english', coalesce(dc.source, '') || ' ' || coalesce(dc.section_heading, '') || ' ' || dc.content),
        text_query
      ) as text_score
    from public.document_chunks dc
    where text_query is not null
      and dc.metadata @> filter
      and to_tsvector('english', coalesce(dc.source, '') || ' ' || coalesce(dc.section_heading, '') || ' ' || dc.content) @@ text_query
      and exists (
        select 1
        from public.documents d
        where d.id = dc.document_id and d.metadata->>'ingest_status' = 'indexed'
        offset 0
      )
    order by text_score desc
    limit text_limit
  ),
  text_matches as (
    select tc.id, row_number() over (order by tc.text_score desc) as text_rank, tc.text_score
    from text_candidates tc
  ),
  candidates as (
    select vm.id from vector_matches vm
    union
    select tm.id from text_matches tm
  ),
  scored as (
    select
      dc.id,
      dc.document_id,
      dc.source,
      dc.chunk_index,
      dc.chunk_type,
      dc.section_heading,
      dc.page_start,
      dc.page_end,
      dc.content,
      dc.metadata,
      coalesce(vm.vector_similarity, 0) as vector_similarity,
      coalesce(least(tm.text_score, 1), 0) as text_score,
      coalesce(1.0 / (60 + vm.vector_rank), 0) as vector_rrf,
      coalesce(1.0 / (60 + tm.text_rank), 0) as text_rrf,
      (
        case
          when sq.raw_query is not null
            and lower(dc.source) <> ''
            and sq.lower_query like '%' || lower(regexp_replace(dc.source, '\.[^.]+$', '')) || '%'
          then 0.08
          else 0
        end
        +
        case
          when sq.raw_query is not null
            and dc.section_heading is not null
            and length(dc.section_heading) >= 4
            and sq.lower_query like '%' || lower(dc.section_heading) || '%'
          then 0.05
          else 0
        end
        +
        case
          when dc.chunk_type = 'faq'
            and sq.lower_query ~ '\m(faq|question|answer)\M'
          then 0.03
          else 0
        end
        +
        case
          when dc.chunk_type = 'procedure'
            and sq.lower_query ~ '\m(process|procedure|workflow|step|steps|how)\M'
          then 0.03
          else 0
        end
      ) as metadata_boost
    from candidates c
    join public.document_chunks dc on dc.id = c.id
    left join vector_matches vm on vm.id = dc.id
    left join text_matches tm on tm.id = dc.id
    cross join search_input sq
  )
  select
    scored.id,
    scored.document_id,
    scored.source,
    scored.chunk_index,
    scored.chunk_type,
    scored.section_heading,
    scored.page_start,
    scored.page_end,
    scored.content,
    scored.metadata,
    (
      (0.70 * scored.vector_similarity)
      + (0.20 * scored.text_score)
      + (0.05 * (scored.vector_rrf + scored.text_rrf) * 60)
      + scored.metadata_boost
    )::float as similarity
  from scored
  order by similarity desc, vector_similarity desc, text_score desc
  limit match_count;
end;
$$;
