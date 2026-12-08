from django.contrib import admin, messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .descriptions import DescriptionError, generate_description
from .models import Brand, Category, Product, ProductVariant, ProductImage


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 1


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 1


@admin.register(Brand)
class BrandAdmin(admin.ModelAdmin):
    list_display = ['name', 'country']
    search_fields = ['name']


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'slug', 'parent']
    list_filter = ['parent']
    search_fields = ['name']
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ['name', 'brand', 'category', 'get_min_price', 'get_max_price', 'created_at']
    list_filter = ['brand', 'category', 'created_at']
    search_fields = ['name', 'description']
    prepopulated_fields = {'slug': ('name',)}
    inlines = [ProductVariantInline, ProductImageInline]

    def get_min_price(self, obj):
        return f"${obj.get_min_price()}"
    get_min_price.short_description = 'Min Price'

    def get_max_price(self, obj):
        return f"${obj.get_max_price()}"
    get_max_price.short_description = 'Max Price'

    def get_urls(self):
        custom_urls = [
            path(
                '<int:product_id>/generate-description/',
                # admin_view keeps the page staff-only, like the rest of the admin.
                self.admin_site.admin_view(self.generate_description_view),
                name='products_product_generate_description',
            ),
        ]
        return custom_urls + super().get_urls()

    def generate_description_view(self, request: HttpRequest, product_id: int) -> HttpResponse:
        product = get_object_or_404(Product, pk=product_id)
        change_url = reverse('admin:products_product_change', args=[product.pk])

        if request.method == 'POST':
            if not self.has_change_permission(request, product):
                return redirect(change_url)
            draft = request.POST.get('description', '').strip()
            if not draft:
                messages.error(request, 'The draft was empty, so nothing was saved.')
                return redirect(request.path)
            product.description = draft
            product.save(update_fields=['description', 'updated_at'])
            messages.success(request, 'Description saved.')
            return redirect(change_url)

        draft = ''
        error = ''
        try:
            draft = generate_description(product)
        except DescriptionError as exc:
            error = str(exc)

        context = {
            **self.admin_site.each_context(request),
            'opts': self.model._meta,
            'original': product,
            'title': f'Generate description: {product.name}',
            'draft': draft,
            'error': error,
            'change_url': change_url,
            'can_save': self.has_change_permission(request, product),
        }
        return TemplateResponse(request, 'admin/products/product/generate_description.html', context)


@admin.register(ProductVariant)
class ProductVariantAdmin(admin.ModelAdmin):
    list_display = ['product', 'size', 'color', 'price', 'stock_qty', 'sku']
    list_filter = ['size', 'color', 'product__category']
    search_fields = ['product__name', 'sku', 'color']


@admin.register(ProductImage)
class ProductImageAdmin(admin.ModelAdmin):
    list_display = ['product', 'variant', 'sort_order', 'alt_text']
    list_filter = ['product__category']
    search_fields = ['product__name', 'alt_text']
