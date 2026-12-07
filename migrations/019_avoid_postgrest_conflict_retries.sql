begin;

-- PostgREST can retry 40001 indefinitely. These conflicts require the caller
-- to acquire a fresh lease or reload categorization before retrying.
create or replace function public.assert_operation(p_name text, p_token uuid) returns void
language plpgsql security invoker set search_path=public as $$
begin
  perform 1 from operation_leases where name=p_name and token=p_token and expires_at>clock_timestamp() for update;
  if not found then raise sqlstate 'PT409' using message='Operation ownership expired'; end if;
end; $$;

create or replace function public.begin_categorized_revision(
  p_document jsonb, p_token uuid, p_expected_categorization jsonb
) returns jsonb language plpgsql security invoker set search_path=public,extensions as $$
declare current_categorization jsonb;
begin
  perform assert_operation('documents:ingest',p_token);
  insert into documents(source,kind,title,metadata)
  values(p_document->>'source',p_document->>'kind',p_document->>'title','{"ingest_status":"indexing"}'::jsonb)
  on conflict(source) do nothing;
  select coalesce(metadata->'categorization','{}'::jsonb) into current_categorization
    from documents where source=p_document->>'source' for update;
  if current_categorization is distinct from p_expected_categorization then
    raise sqlstate 'PT409' using message='Document categorization changed during extraction; retry ingestion';
  end if;
  return begin_consistent_revision(p_document,p_token);
end; $$;

commit;
