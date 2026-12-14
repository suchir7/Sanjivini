# Official hospital directory

`hospital_directory.csv` is the National Hospital Directory with Geo Code and additional parameters supplied for the Sanjivini project. It is imported once into Supabase by `backend/scripts/import_hospital_directory.py`. Runtime patient location lookup uses this local official cache plus Geoapify live healthcare POIs.
