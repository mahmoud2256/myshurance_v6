-- v8: اسم الخطة (Plan) للأعضاء - بيستخدمه استيراد الشيتات اللي فيها خطط بأسماء (زي SSC)
alter table members add column if not exists plan text;
