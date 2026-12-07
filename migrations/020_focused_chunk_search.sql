begin;

create or replace function public.match_document_chunks_lexical(
  query_text text,
  match_count integer default 8
)
returns table (
  id uuid, document_id uuid, source text, chunk_index integer, chunk_type text,
  section_heading text, page_start integer, page_end integer, content text,
  metadata jsonb, similarity double precision
)
language sql
stable
security invoker
set search_path = pg_catalog
set plan_cache_mode = 'force_custom_plan'
as $$
  select dc.id, dc.document_id, dc.source, dc.chunk_index, dc.chunk_type,
         dc.section_heading, dc.page_start, dc.page_end, dc.content, dc.metadata,
         least(1, ts_rank_cd(
           to_tsvector('english', coalesce(dc.source, '') || ' ' || coalesce(dc.section_heading, '') || ' ' || dc.content),
           websearch_to_tsquery('english', query_text)
         ))::double precision as similarity
  from public.document_chunks dc
  where to_tsvector('english', coalesce(dc.source, '') || ' ' || coalesce(dc.section_heading, '') || ' ' || dc.content)
        @@ websearch_to_tsquery('english', query_text)
    and exists (
      select 1 from public.documents d
      where d.id = dc.document_id and d.metadata->>'ingest_status' = 'indexed'
      offset 0
    )
  order by ts_rank_cd(
    to_tsvector('english', coalesce(dc.source, '') || ' ' || coalesce(dc.section_heading, '') || ' ' || dc.content),
    websearch_to_tsquery('english', query_text)
  ) desc, dc.id
  limit least(8, greatest(0, match_count));
$$;

revoke all on function public.match_document_chunks_lexical(text, integer) from public, anon, authenticated;
grant execute on function public.match_document_chunks_lexical(text, integer) to service_role;

commit;
