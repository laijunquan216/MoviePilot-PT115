import uuid
items=api('/storage/options')
print('instances',len(items),'115',sum(x['type']=='u115' for x in items))
if not any(x['name']=='PT115-Test' for x in items):
    data=[dict(id=x['id'],type=x['type'],name=x['name']) for x in items]
    data.append(dict(id='storage-'+str(uuid.uuid4()),type='u115',name='PT115-Test'))
    req=Request("http://127.0.0.1:3001/api/v1/storage/instances",json.dumps(data).encode(),{'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    with urlopen(req, timeout=15) as resp:
        assert json.load(resp)['success']
new=api('/storage/options')
x,=[i for i in new if i['name']=='PT115-Test']
assert x['type']=='u115' and x['id'].startswith('storage-')
assert all(any(z['id']==i['id'] and z['type']==i['type'] for z in new) for i in items)
print("PT115-Test unique local ID OK, no login")
