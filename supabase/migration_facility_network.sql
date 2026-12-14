-- Run this once in the Supabase SQL editor for an existing Sanjivini project.
alter table public.facilities add column if not exists ownership_type text default 'UNKNOWN';
alter table public.facilities add column if not exists facility_level text;
alter table public.facilities add column if not exists mandal text;
alter table public.facilities add column if not exists village text;
create index if not exists facilities_status_idx on public.facilities(status);
create index if not exists facilities_ownership_idx on public.facilities(ownership_type);
create index if not exists facilities_district_idx on public.facilities(district);
create index if not exists facilities_mandal_idx on public.facilities(mandal);
update public.facilities set ownership_type='GOVERNMENT' where coalesce(ownership_type,'UNKNOWN')='UNKNOWN' and upper(coalesce(type,'')) in ('PHC','CHC','SUB_CENTRE','SUB-CENTRE','RURAL_HOSPITAL','AREA_HOSPITAL','DISTRICT_HOSPITAL','GOVERNMENT_HOSPITAL');
update public.facilities set facility_level=upper(replace(coalesce(type,'FACILITY'),' ','_')) where facility_level is null;

-- Live facility discovery metadata
alter table public.facilities add column if not exists source text;
alter table public.facilities add column if not exists address text;

-- Fast radius lookup. Requires Postgres; avoids downloading the whole facility table per Telegram request.
create or replace function public.nearby_facilities_geo(
  p_lat double precision,
  p_lon double precision,
  p_radius_km double precision default 25,
  p_ownership text default null,
  p_limit integer default 200
)
returns table (
  id bigint, facility_code text, name text, type text, district text, state text,
  latitude double precision, longitude double precision, contact text,
  services jsonb, diagnostics jsonb, beds integer, occupied_beds integer, staff_count integer,
  emergency_available boolean, status text, created_at timestamptz,
  ownership_type text, facility_level text, mandal text, village text, source text, address text,
  distance_km double precision
)
language sql stable
as $$
  select f.id, f.facility_code, f.name, f.type, f.district, f.state,
         f.latitude, f.longitude, f.contact, f.services, f.diagnostics, f.beds,
         f.occupied_beds, f.staff_count, f.emergency_available, f.status, f.created_at,
         f.ownership_type, f.facility_level, f.mandal, f.village, f.source, f.address,
         6371.0 * 2 * asin(sqrt(
           power(sin(radians(f.latitude - p_lat) / 2), 2) +
           cos(radians(p_lat)) * cos(radians(f.latitude)) *
           power(sin(radians(f.longitude - p_lon) / 2), 2)
         )) as distance_km
  from public.facilities f
  where f.status = 'OPERATIONAL'
    and (p_ownership is null or upper(coalesce(f.ownership_type,'UNKNOWN')) = upper(p_ownership))
    and f.latitude between p_lat - (p_radius_km / 111.0) and p_lat + (p_radius_km / 111.0)
    and f.longitude between p_lon - (p_radius_km / (111.0 * greatest(cos(radians(p_lat)), 0.15)))
                         and p_lon + (p_radius_km / (111.0 * greatest(cos(radians(p_lat)), 0.15)))
  order by distance_km
  limit greatest(1, least(p_limit, 500));
$$;
