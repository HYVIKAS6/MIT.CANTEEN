import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app import create_app, db
from werkzeug.security import generate_password_hash


class OrderingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        env = patch.dict(os.environ, {'MIT_BITE_INSTANCE': self.folder.name, 'MIT_BITE_SECRET': secrets.token_hex(32)})
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app({'TESTING': True})
        self.student = self.app.test_client()
        self.staff = self.app.test_client()
        for command in ('init-db', 'seed-demo'):
            result = self.app.test_cli_runner().invoke(args=[command])
            self.assertEqual(result.exit_code, 0, result.exception)
        self.password = secrets.token_urlsafe(24)
        with self.app.app_context(), db() as con:
            con.execute('INSERT INTO admins(username,password) VALUES(?,?)', ('kitchen-admin',generate_password_hash(self.password)))
            self.ids = {row['name']:str(row['id']) for row in con.execute('SELECT * FROM menu')}
        self.register(self.student,'student_one')
        self.staff.get('/admin/login')
        result = self.staff.post('/admin/login', data={'csrf':self.csrf(self.staff),'username':'kitchen-admin','password':self.password})
        self.assertEqual(result.status_code,302)
        self.staff.get('/admin/kitchen')

    def csrf(self, client):
        with client.session_transaction() as sess:
            return sess['csrf']

    def register(self, client, name):
        client.get('/account/register')
        response = client.post('/account/register', data={'username':name,'password':self.password,'csrf':self.csrf(client)})
        self.assertEqual(response.status_code,302)

    def payload(self, client):
        self.assertEqual(client.get('/checkout').status_code,200)
        with client.session_transaction() as sess:
            key=sess['checkout_key']
        return {'guest':'Demo Student','usn':'DEMO0001','notes':'','slot':client.get('/api/slots?prep=10').json['slots'][0]['value'],
                'key':key,'items':{self.ids['Masala Dosa']:1,self.ids['Punjabi Samosa']:2}}

    def send(self, client, payload):
        return client.post('/api/orders',json=payload,headers={'X-CSRF-Token':self.csrf(client)})

    def test_ticket_lifecycle(self):
        payload=self.payload(self.student)
        response=self.send(self.student,payload)
        self.assertEqual(response.status_code,200,response.data)
        url=response.json['url']
        self.assertEqual(self.send(self.student,payload).json['url'],url)
        with self.app.app_context(), db() as con:
            order=con.execute('SELECT * FROM orders WHERE demo=0').fetchall()
            self.assertEqual(len(order),1)
            order=order[0]
            self.assertEqual(order['total'],10500)
            quantities=con.execute('SELECT name,price,quantity FROM order_items WHERE order_id=? ORDER BY name',(order['id'],)).fetchall()
            self.assertEqual([tuple(r) for r in quantities],[('Masala Dosa',6500,1),('Punjabi Samosa',2000,2)])
            con.execute('UPDATE menu SET price=9999 WHERE id=?',(self.ids['Masala Dosa'],))
        self.assertIn('₹105',self.student.get(url).text)
        self.assertIn(order['token'],self.staff.get('/admin/kitchen?token='+order['token']).text)
        self.assertNotIn('<h3>'+order['token']+'</h3>',self.staff.get('/admin/kitchen?token=missing').text)
        for target,code in [('Collected',400),('Preparing',303),('Ready',303)]:
            result=self.staff.post(f"/admin/orders/{order['id']}/status",data={'csrf':self.csrf(self.staff),'status':target})
            self.assertEqual(result.status_code,code)
        self.assertEqual(self.student.get('/api'+url).json['status'],'Ready')
        self.assertIn(order['token'],self.student.get('/my-orders').text)
        another=self.app.test_client()
        self.register(another,'student_two')
        for route in (url,url+'/track','/api'+url):
            self.assertEqual(another.get(route).status_code,404)
        self.assertEqual(self.student.get('/admin').location,'/admin/login')
        self.assertEqual(self.student.post('/admin/orders/1/status',data={'csrf':self.csrf(self.student),'status':'Ready'}).status_code,403)
        restarted=create_app({'TESTING':True}).test_client()
        restarted.set_cookie('session',self.student.get_cookie('session').value)
        self.assertIn(order['token'],restarted.get(url).text)

    def test_stock_slot_price_and_csrf(self):
        data=self.payload(self.student)
        self.assertEqual(self.student.post('/api/orders',json=data).status_code,400)
        for changed in ({'slot':'2001-01-01T09:00:00+05:30'},{'total':1},{'items':{self.ids['Masala Dosa']:-1}}):
            self.assertEqual(self.send(self.student,data|changed).status_code,400)
        with self.app.app_context(), db() as con:
            con.execute('UPDATE menu SET available=0 WHERE id=?',(self.ids['Punjabi Samosa'],))
        self.assertIn('Punjabi Samosa',self.send(self.student,data).json['error'])
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT COUNT(*) FROM orders WHERE demo=0').fetchone()[0],0)
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?',(self.ids['Masala Dosa'],)).fetchone()[0],40)

    def test_capacity_and_restoration(self):
        other=self.app.test_client()
        a,b=self.payload(self.student),self.payload(other)
        with self.app.app_context(), db() as con:
            con.execute('UPDATE settings SET capacity=1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda args:self.send(*args),[(self.student,a),(other,b)]))
        self.assertEqual(sorted(r.status_code for r in results),[200,400])
        with self.app.app_context():
            order=db().execute('SELECT id FROM orders WHERE demo=0').fetchone()[0]
        for expected in (303,400):
            self.assertEqual(self.staff.post(f'/admin/orders/{order}/status',data={'csrf':self.csrf(self.staff),'status':'Cancelled'}).status_code,expected)
        with self.app.app_context():
            self.assertEqual(db().execute('SELECT stock FROM menu WHERE id=?',(self.ids['Masala Dosa'],)).fetchone()[0],40)

    def test_staff_edits_change_student_menu(self):
        path='/admin/menu/'+self.ids['Punjabi Samosa']
        self.assertEqual(self.staff.get(path).status_code,200)
        with self.app.app_context():
            item=db().execute('SELECT * FROM menu WHERE id=?',(self.ids['Punjabi Samosa'],)).fetchone()
        form={'csrf':self.csrf(self.staff),'name':item['name'],'description':item['description'],
              'category':item['category_id'],'dietary':item['dietary'],'price':'20.50','prep':10,
              'low_stock':2,'stock':-3}
        pending=self.payload(self.student)
        self.assertEqual(self.staff.post(path,data=form).status_code,303)
        self.assertIn('Punjabi Samosa',self.send(self.student,pending).json['error'])
        self.assertIn('₹20.50',self.student.get('/menu').text)
        pending['items'].pop(self.ids['Punjabi Samosa'])
        self.assertEqual(self.send(self.student,pending).status_code,200)
        form.update(name='Demo lime tea', stock=7, available='on')
        self.assertEqual(self.staff.post('/admin/menu/new',data=form).status_code,303)
        self.assertIn('Demo lime tea',self.student.get('/menu').text)

    def test_pages_assets_and_database_setup(self):
        from pathlib import Path
        from app import ROOT
        for route in ['/','/menu','/checkout','/my-orders','/account/login','/account/register']:
            self.assertEqual(self.student.get(route).status_code,200,route)
        for route in ['/admin','/admin/menu','/admin/kitchen','/admin/reports','/admin/reports.csv','/admin/settings']:
            self.assertEqual(self.staff.get(route).status_code,200,route)
        with self.app.app_context():
            before=[tuple(row) for row in db().execute('SELECT id,reference,token FROM orders ORDER BY id')]
            names=[r[0] for r in db().execute('SELECT image FROM menu')]
        for name in names:
            self.assertTrue((ROOT/'static'/'images'/name).is_file(),name)
        for command in ('init-db','seed-demo'):
            self.assertEqual(self.app.test_cli_runner().invoke(args=[command]).exit_code,0)
        with self.app.app_context():
            self.assertEqual(before,[tuple(row) for row in db().execute('SELECT id,reference,token FROM orders ORDER BY id')])
        self.assertIn('127.0.0.1:7100',(ROOT/'deployment/nginx.conf').read_text())
        unit=(ROOT/'deployment/mit-bite.service').read_text()
        self.assertIn('127.0.0.1:7100',unit)
        self.assertIn('run:app',unit)
