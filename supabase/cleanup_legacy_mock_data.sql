-- Optional cleanup for an older Sanjivini build that inserted the bundled demo rows.
-- This only targets the known legacy demo identifiers from that build.
-- It does not delete real records with other identifiers.

begin;

delete from public.alerts
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
)
   or facility_id in (
  select id from public.facilities
  where facility_code in ('PHC-PUN-01','PHC-PUN-02','RH-PUN-01','DH-PUN-01')
);

delete from public.messages
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
);

delete from public.consultations
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
);

delete from public.lab_reports
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
);

delete from public.referrals
where referral_code in ('R-5001','R-5002','R-5003');

delete from public.followups
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
);
delete from public.appointments
where patient_id in (
  select id from public.patients
  where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005')
);
delete from public.medicines
where facility_id in (
  select id from public.facilities
  where facility_code in ('PHC-PUN-01','PHC-PUN-02','RH-PUN-01','DH-PUN-01')
);
delete from public.patients
where patient_code in ('P-1001','P-1002','P-1003','P-1004','P-1005');
delete from public.facilities
where facility_code in ('PHC-PUN-01','PHC-PUN-02','RH-PUN-01','DH-PUN-01');

commit;
