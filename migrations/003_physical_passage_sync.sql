begin;

alter table public.parking_events
  add column if not exists passage_basis text check (passage_basis = 'inferred_clearance'),
  add column if not exists feedback_id text;

-- Import a completed physical passage in one transaction, with the original identities.
create or replace function public.parking_import_physical_passage(
  p_event jsonb, p_observation jsonb, p_media jsonb
) returns jsonb language plpgsql set search_path=public as $$
declare
  incoming public.parking_events;
  previous public.parking_events;
  observation public.parking_observations;
  photo_path text;
begin
  perform pg_advisory_xact_lock(884321,1);
  incoming := jsonb_populate_record(null::public.parking_events,p_event);
  observation := jsonb_populate_record(null::public.parking_observations,p_observation);

  if incoming.approved is distinct from true
     or incoming.passage_basis is distinct from 'inferred_clearance'
     or coalesce(incoming.feedback_id,'') = ''
     or incoming.observation_id is distinct from observation.id
     or incoming.camera is distinct from observation.camera
     or (incoming.camera,incoming.reason) not in (('entrance','entry_registered'),('exit','exit_registered'))
     or incoming.session_id is null or incoming.space_id is null or incoming.camera is null or incoming.reason is null
  then raise exception 'Invalid completed physical passage'; end if;

  select * into previous from public.parking_events where id=incoming.id;
  if found then
    if previous is distinct from incoming then raise exception 'Conflicting physical passage event'; end if;
    return jsonb_build_object('event_id',incoming.id);
  end if;

  photo_path := 'observations/' || observation.id || '/photo.jpg';
  if observation.photo_id is null or jsonb_array_length(p_media) <> (case when observation.crop_id is null then 1 else 2 end)
     or not exists (select 1 from jsonb_to_recordset(p_media) as m(id uuid,object_path text)
                    where m.id=observation.photo_id and m.object_path=photo_path)
     or (observation.crop_id is not null and not exists (
         select 1 from jsonb_to_recordset(p_media) as m(id uuid,object_path text)
         where m.id=observation.crop_id and m.object_path='observations/' || observation.id || '/crop.jpg'))
  then raise exception 'Invalid physical passage photo references'; end if;

  insert into public.parking_media(id,object_path,bytes,created_at)
    select m.id,m.object_path,m.bytes,m.created_at
    from jsonb_to_recordset(p_media) as m(id uuid,object_path text,bytes integer,created_at timestamptz);
  insert into public.parking_observations(id,camera,fingerprint,photo_id,crop_id,recognition,created_at)
    values(observation.id,observation.camera,observation.fingerprint,observation.photo_id,
           observation.crop_id,observation.recognition,observation.created_at);

  if incoming.camera='entrance' then
    insert into public.parking_sessions(session_id,vehicle_type,license_plate,status,entered_at,image_path,
             space_id,entrance_observation_id)
      values(incoming.session_id,incoming.vehicle_type,incoming.plate,'still_in',incoming.created_at,
             photo_path,incoming.space_id,observation.id);
  else
    update public.parking_sessions set status='left',exited_at=incoming.created_at,
           exit_observation_id=observation.id
    where session_id=incoming.session_id and status='still_in' and entered_at<=incoming.created_at
          and license_plate=incoming.plate and vehicle_type=incoming.vehicle_type and space_id=incoming.space_id;
    if not found then raise exception 'No matching active physical visit'; end if;
  end if;

  insert into public.parking_events(id,observation_id,request_id,camera,plate,vehicle_type,space_id,
           session_id,approved,reason,created_at,passage_basis,feedback_id)
    values(incoming.id,incoming.observation_id,incoming.request_id,incoming.camera,incoming.plate,
           incoming.vehicle_type,incoming.space_id,incoming.session_id,incoming.approved,incoming.reason,
           incoming.created_at,incoming.passage_basis,incoming.feedback_id);
  return jsonb_build_object('event_id',incoming.id);
end $$;

revoke all on function public.parking_import_physical_passage(jsonb,jsonb,jsonb) from public,anon,authenticated;
grant execute on function public.parking_import_physical_passage(jsonb,jsonb,jsonb) to service_role;
notify pgrst,'reload schema';
commit;
