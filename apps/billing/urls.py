from django.urls import path

from . import views

app_name = 'billing'

urlpatterns = [
    path('packages/', views.PackageListView.as_view(), name='packages'),
    path('packages/create/', views.PackageCreateView.as_view(), name='package-create'),
    path('packages/<int:pk>/edit/', views.PackageUpdateView.as_view(), name='package-update'),
    path('packages/<int:pk>/delete/', views.PackageDeleteView.as_view(), name='package-delete'),

    path('invoices/', views.InvoiceListView.as_view(), name='invoices'),
    path('invoices/<int:pk>/', views.InvoiceDetailView.as_view(), name='invoice-detail'),
    path('invoices/raise/<int:subscriber_pk>/', views.raise_invoice, name='raise-invoice'),

    path('payments/', views.PaymentListView.as_view(), name='payments'),
    path('receipt/<int:pk>/', views.receipt, name='receipt'),

    # the collector flow
    path('collect/', views.collect, name='collect'),
    path('collect/<int:pk>/', views.collect, name='collect-invoice'),
]
